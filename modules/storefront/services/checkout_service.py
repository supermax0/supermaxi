from __future__ import annotations

import json
import re
from datetime import datetime

from extensions import db
from models.customer import Customer
from models.invoice import Invoice
from models.order_item import OrderItem
from models.product import Product
from utils.branch_migration import get_default_branch
from utils.branch_stock_service import BranchStockError
from utils.order_stock_lock import apply_stock_actions, check_stock_rows, mark_order_stock_locked
from utils.order_stock_lock import clear_order_stock_lock
from utils.order_stock_policy import deferred_stock_enabled
from utils.product_color_service import ProductColorError, effective_color_buy_price
from utils.trade_in_service import sync_trade_in_receipts

SERVICE_SHIPPING_BARCODE = "__SF_SHIPPING__"
SERVICE_DISCOUNT_BARCODE = "__SF_DISCOUNT__"


def _safe_int(value, default=0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _get_or_create_service_product(name: str, barcode: str, tenant_id: int | None) -> Product:
    product = Product.query.filter_by(barcode=barcode, tenant_id=tenant_id).first()
    if product:
        return product
    product = Product(
        name=name,
        barcode=barcode,
        buy_price=0,
        sale_price=0,
        quantity=0,
        active=False,
        tenant_id=tenant_id,
        description="منتج نظامي للمتجر الإلكتروني — لا يظهر في الكatalog",
        meta_json=json.dumps({"storefront_service": True}),
    )
    db.session.add(product)
    db.session.flush()
    return product


class StorefrontCheckoutService:
    def validate_form(self, form_data: dict, cart_items: list[dict]) -> tuple[bool, str]:
        name = str(form_data.get("customer_name") or "").strip()
        phone = str(form_data.get("phone") or "").strip()
        city = str(form_data.get("city") or "").strip()
        address = str(form_data.get("address") or "").strip()

        if not name:
            return False, "يرجى إدخال الاسم الكامل."
        if not phone:
            return False, "يرجى إدخال رقم الهاتف."
        if len(re.sub(r"\D+", "", phone)) < 8:
            return False, "رقم الهاتف غير صحيح."
        if len(city) < 2:
            return False, "يرجى إدخال المحافظة بشكل صحيح."
        if not address:
            return False, "يرجى إدخال العنوان."
        if len(address) < 5:
            return False, "العنوان قصير جداً."
        if not cart_items:
            return False, "سلة الطلب فارغة."

        return True, ""

    def create_invoice_from_cart(
        self,
        cart_items: list[dict],
        form_data: dict,
        shipping_fee: int,
        discount_amount: int,
    ) -> tuple[bool, str, dict]:
        ok, msg = self.validate_form(form_data, cart_items)
        if not ok:
            return False, msg, {}

        name = str(form_data.get("customer_name") or "").strip()
        phone = str(form_data.get("phone") or "").strip()
        city = str(form_data.get("city") or "").strip()
        address = str(form_data.get("address") or "").strip()
        notes = str(form_data.get("notes") or "").strip()

        first_product = Product.query.get(cart_items[0]["id"]) if cart_items else None
        tenant_id = getattr(first_product, "tenant_id", None)

        customer = Customer.query.filter_by(phone=phone, tenant_id=tenant_id).first()
        if customer:
            customer.name = name
            if city:
                customer.city = city
            if address:
                customer.address = address
            if notes:
                customer.notes = notes
        else:
            customer = Customer(
                name=name,
                phone=phone,
                city=city or None,
                address=address,
                notes=notes or None,
                tenant_id=tenant_id,
            )
            db.session.add(customer)
            db.session.flush()

        subtotal = sum(int(i["line_total"]) for i in cart_items)
        net_subtotal = max(0, subtotal - discount_amount)
        shipping_fee = max(0, _safe_int(shipping_fee, 0))
        grand_total = net_subtotal

        default_branch = get_default_branch()
        preferred_branch_id = default_branch.id if default_branch else None
        stock_rows = []
        for item in cart_items:
            product = Product.query.get(item["id"])
            if not product:
                return False, f"المنتج غير موجود: {item['name']}", {}
            from utils.product_options import validate_selection
            try:
                validate_selection(product, item.get("color") or "")
            except ProductColorError as exc:
                db.session.rollback()
                return False, str(exc), {}
            stock_rows.append({
                "product": product,
                "product_id": product.id,
                "quantity": int(item["quantity"]),
                "variant_color": item.get("color") or None,
            })
        defer_stock = deferred_stock_enabled()
        stock_check = check_stock_rows(stock_rows, preferred_branch_id=preferred_branch_id) if not defer_stock else None

        exchange_note = form_data.get("_store_exchange", "") if any(
            row.get("sale_mode") == "exchange" for row in cart_items
        ) else ""
        marker = "استبدال من المتجر | " if exchange_note else ""
        invoice = Invoice(
            customer_id=customer.id,
            customer_name=customer.name,
            employee_id=None,
            employee_name=None,
            tenant_id=tenant_id,
            branch_id=preferred_branch_id,
            total=grand_total,
            status="تم الطلب",
            payment_status="غير مسدد",
            note=(
                f"طلب من متجر المنتجات | COD | {marker}city={city} | "
                f"shipping={shipping_fee} | discount={discount_amount} | notes={exchange_note or notes}"
            ),
            created_at=datetime.utcnow(),
            stock_is_deducted=False,
        )
        db.session.add(invoice)
        db.session.flush()

        invoice_branch_id = preferred_branch_id
        for idx, item in enumerate(cart_items):
            product = Product.query.get(item["id"])
            if not product:
                db.session.rollback()
                return False, f"المنتج غير موجود: {item['name']}", {}
            fulfillment_branch_id = (
                stock_check.actions[idx].fulfillment_branch_id
                if stock_check and stock_check.can_fulfill and idx < len(stock_check.actions)
                else None
            )
            if invoice_branch_id is None:
                invoice_branch_id = fulfillment_branch_id
            unit_iqd = int(item.get("price_iqd") or item.get("price") or 0)
            line_total = unit_iqd * int(item["quantity"])
            db.session.add(
                OrderItem(
                    invoice_id=invoice.id,
                    product_id=product.id,
                    product_name=product.name,
                    quantity=int(item["quantity"]),
                    price=unit_iqd,
                    cost=effective_color_buy_price(product, item.get("color")),
                    total=line_total,
                    fulfillment_branch_id=fulfillment_branch_id,
                    variant_color=item.get("color") or None,
                    sale_mode=item.get("sale_mode") or "normal",
                    trade_in_source_product_id=None,
                    trade_in_source_product_name=None,
                )
            )
        if defer_stock:
            clear_order_stock_lock(invoice)
        elif stock_check.can_fulfill:
            try:
                apply_stock_actions(stock_check.actions, invoice=invoice)
                invoice.stock_is_deducted = True
                invoice.stock_deducted_at = datetime.utcnow()
            except (BranchStockError, ProductColorError) as exc:
                db.session.rollback()
                return False, str(exc), {}
        else:
            mark_order_stock_locked(invoice, stock_check.reason_text)
        if invoice_branch_id:
            invoice.branch_id = invoice_branch_id

        db.session.flush()
        sync_trade_in_receipts(invoice)

        if discount_amount > 0:
            discount_product = _get_or_create_service_product("خصم كوبون", SERVICE_DISCOUNT_BARCODE, tenant_id)
            db.session.add(
                OrderItem(
                    invoice_id=invoice.id,
                    product_id=discount_product.id,
                    product_name="خصم كوبون",
                    quantity=1,
                    price=-discount_amount,
                    cost=0,
                    total=-discount_amount,
                )
            )

        db.session.commit()

        return True, "تم استلام طلبك بنجاح.", {
            "invoice_id": invoice.id,
            "items_count": len(cart_items),
            "subtotal": subtotal,
            "discount_amount": discount_amount,
            "net_subtotal": net_subtotal,
            "shipping_fee": shipping_fee,
            "grand_total": grand_total,
            "customer_name": customer.name,
            "stock_locked": bool(getattr(invoice, "is_stock_locked", False)),
            "stock_lock_reason": getattr(invoice, "stock_lock_reason", None),
        }
