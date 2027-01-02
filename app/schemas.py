"""Pydantic request/response models shared across routes."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import AliasChoices, BaseModel, Field, field_validator, model_validator


# ---- Sessions ------------------------------------------------------------

class SessionCreate(BaseModel):
    order_type: str = Field(default="dine_in", pattern="^(dine_in|takeaway)$")
    # Table number for dine-in (short). Optional for takeaway.
    table_number: str = Field(default="", max_length=32)
    # Customer name for takeaway (longer human names allowed).
    customer_name: str = Field(default="", max_length=80)
    restaurant: str = Field(default="demo", max_length=64)


class SessionInfo(BaseModel):
    session_id: str
    table_number: str
    customer_name: str = ""
    order_type: str = "dine_in"
    # Tenant slug (backend identity). Optional and only populated on the
    # slug-based create path, where the caller already supplied the slug. The
    # token-resolution path (GET /session/{token}) leaves this empty so the
    # slug never leaks to a customer who only holds an opaque QR token.
    restaurant: Optional[str] = None
    restaurant_name: str = ""  # display name (may repeat across outlets)
    zone: Optional[str] = None  # pricing zone resolved from the table
    cart: List["CartItem"] = []
    payment_mode: str = "prepaid"


# ---- QR tokens -----------------------------------------------------------

class QrResolveRequest(BaseModel):
    """Trade an opaque QR token (?r=...) for a session. The token is the only
    tenant reference the customer ever holds."""
    token: str = Field(..., min_length=1, max_length=128)
    # Stable per-browser id (localStorage). Lets us continue this device's cart
    # on a rescan instead of starting over.
    device_id: str = Field(default="", max_length=128)


class QrSession(BaseModel):
    """Customer-safe session payload. Deliberately omits slug / tenant_id and
    any backend identifier — only what a guest may see."""
    session_id: str
    table_number: str
    restaurant_name: str = ""  # display name only
    order_type: str = "dine_in"
    zone: Optional[str] = None  # pricing zone label (customer-safe, affects price)
    cart: List["CartItem"] = []
    # True when we continued an existing device session (kept the cart) vs.
    # started a fresh one. Purely informational for the widget.
    continued: bool = False
    payment_mode: str = "prepaid"


class QrTokenRequest(BaseModel):
    """Staff-only: mint (or fetch) a durable table or takeaway token."""
    restaurant: str = Field(..., max_length=64)
    table_number: Optional[str] = Field(default=None, max_length=32)
    mode: str = Field(default="table", pattern="^(table|takeaway)$")


class QrTokenResponse(BaseModel):
    token: str
    table_number: Optional[str] = None
    mode: str = "table"


class QrTakeawaySessionRequest(BaseModel):
    token: str = Field(..., min_length=1, max_length=128)
    customer_name: str = Field(..., min_length=1, max_length=120)
    device_id: str = Field(default="", max_length=128)


# ---- Cart / Menu ---------------------------------------------------------

class CartItem(BaseModel):
    name: str
    price: float = 0.0
    quantity: int = Field(default=1, ge=1)
    # Optional free-text customer note (e.g. "no onions"). Kept as plain text
    # today; the field can later hold a structured value without a migration.
    instructions: str = Field(default="", max_length=200)


class MenuItem(BaseModel):
    id: int
    name: str
    description: Optional[str] = None
    category: Optional[str] = None
    department: Optional[str] = None
    price: Optional[float] = None
    currency: str = "$"
    available: bool = True
    zone_prices: Dict[str, float] = Field(default_factory=dict)


class MenuResponse(BaseModel):
    restaurant: str  # slug (tenant identity)
    restaurant_name: str = ""  # display name, e.g. "Demo 2"
    categories: Dict[str, List[MenuItem]]
    items: List[MenuItem]


# ---- Ask -----------------------------------------------------------------

class AskRequest(BaseModel):
    session_id: str
    question: str = Field(..., min_length=1, max_length=1000)


class AskResponse(BaseModel):
    answer: str
    sources: List[Dict[str, Any]] = []


# ---- Natural-language order parsing --------------------------------------

class OrderParseRequest(BaseModel):
    session_id: str
    text: str = Field(..., min_length=1, max_length=500)


class OrderParseResponse(BaseModel):
    # Resolved cart lines with authoritative DB prices (never from the model).
    items: List[CartItem] = []
    # True when the parser understood at least one orderable item.
    understood: bool = False
    # True when the LLM fallback was available/used; lets the client show a
    # sensible message when parsing is unavailable (e.g. offline demo mode).
    llm_used: bool = False


# ---- Bill ----------------------------------------------------------------

class BillRequest(BaseModel):
    session_id: str
    # Optional cart override; if omitted the server-side session cart is used.
    cart: Optional[List[CartItem]] = None
    format: str = Field(default="json", pattern="^(json|html|pdf)$")


class BillResponse(BaseModel):
    table_number: str
    zone: Optional[str] = None
    line_items: List[Dict[str, Any]]
    subtotal: float
    tax_rate: float
    tax: float
    total: float
    # Per-type breakdown: {subtotal, tax_rate, tax, total} for each.
    food: Dict[str, float] = {}
    beverage: Dict[str, float] = {}
    alcohol: Dict[str, float] = {}
    currency: str
    # Names of cart items the server refused to bill (unknown or sold out).
    # The client uses this to reconcile its local cart and inform the guest.
    dropped: List[str] = []


# ---- Payment -------------------------------------------------------------

class PayRequest(BaseModel):
    session_id: str
    cart: Optional[List[CartItem]] = None


class PayResponse(BaseModel):
    table_number: str
    # NOTE: the tenant slug is intentionally NOT returned here. This response
    # goes to the customer's browser; exposing the slug would leak backend
    # tenant identity. Routing is done server-side from the session.
    payee_name: str
    amount: float
    currency: str
    upi_uri: str
    configured: bool  # False when the tenant has no VPA set yet
    # Names of cart items the server refused to bill (unknown or sold out),
    # so the client can reconcile its local cart and tell the guest.
    dropped: List[str] = []


class UpiUpdate(BaseModel):
    restaurant: str = Field(default="demo", max_length=64)
    upi_vpa: str = Field(..., max_length=128)
    upi_name: str = Field(default="", max_length=128)


class UpiInfo(BaseModel):
    restaurant: str
    upi_vpa: Optional[str] = None
    upi_name: Optional[str] = None
    configured: bool


class PaymentModeUpdate(BaseModel):
    restaurant: str = Field(default="demo", max_length=64)
    payment_mode: str = Field(..., pattern="^(prepaid|postpaid)$")


class PaymentModeInfo(BaseModel):
    restaurant: str
    payment_mode: str


# ---- Orders --------------------------------------------------------------

class OrderCreate(BaseModel):
    session_id: str
    cart: Optional[List[CartItem]] = None
    order_type: str = Field(default="dine_in", pattern="^(dine_in|takeaway)$")
    # Client-generated ID; resending the same ID returns the first order.
    request_id: Optional[str] = Field(default=None, min_length=8, max_length=64,
                                      pattern="^[A-Za-z0-9_-]+$")
    # In the current demo, the client asserts payment. Later this is replaced
    # by a gateway webhook. "paid_unverified" means paid but not yet confirmed.
    payment_status: str = Field(
        default="paid_unverified",
        pattern="^(paid_unverified|verified|unpaid)$",
    )


class OrderItem(BaseModel):
    name: str
    price: float
    quantity: int
    line_total: float
    instructions: str = ""


class Order(BaseModel):
    id: int
    order_no: str
    order_type: str = "dine_in"
    table_number: str
    customer_name: Optional[str] = None
    zone: Optional[str] = None
    items: List[Dict[str, Any]]
    subtotal: float
    tax: float
    total: float
    currency: str
    status: str
    payment_status: str
    created_at: Any


class OrderPlaced(BaseModel):
    id: int
    order_no: str
    order_type: str = "dine_in"
    customer_name: Optional[str] = None
    status: str
    payment_status: str
    total: float
    currency: str
    items: List[Dict[str, Any]] = []


class MyOrder(BaseModel):
    """A single order as the customer's own device may see it.

    Deliberately customer-safe: no tenant_id, slug, internal order id, or
    backend identifiers. ``status`` is the customer-facing label
    (Paid / Preparing / Served / Cancelled), derived from the internal
    kitchen status, not the raw internal value.
    """
    order_no: str
    order_type: str = "dine_in"
    status: str  # Placed | Preparing | Served | Cancelled
    items: List[Dict[str, Any]]
    total: float
    currency: str
    created_at: Any
    order_items: Optional[List[Dict[str, Any]]] = None


class MyOrdersResponse(BaseModel):
    """The customer's view of their current session's orders.

    Every placed order remains visible, with its own items and status, until
    the session's orders are served/cancelled and their payment is verified.
    """
    orders: List[MyOrder] = []
    # True once every order in the session is served/cancelled and the session
    # has been ended — the widget uses this to stop polling and show a "thanks,
    # session closed" state so a new guest never inherits these orders.
    session_ended: bool = False
    payment_mode: str = "prepaid"
    amount_due: float = 0.0


class CloseTableRequest(BaseModel):
    restaurant: str = Field(default="demo", max_length=64)
    table_number: str = Field(..., min_length=1, max_length=16)


class PostpaidBillRequest(BaseModel):
    session_id: str


class PostpaidSettleRequest(BaseModel):
    restaurant: str = Field(default="demo", max_length=64)
    session_id: str
    payment_method: str = Field(default="cash", pattern="^(cash|card|upi|other)$")


class PostpaidBillResponse(BaseModel):
    table_number: str
    line_items: List[Dict[str, Any]]
    subtotal: float
    tax: float
    tax_rate: float = 0.0
    total: float
    food: Dict[str, float] = {}
    beverage: Dict[str, float] = {}
    alcohol: Dict[str, float] = {}
    currency: str
    payment_mode: str = "postpaid"
    payment_status: str = "unpaid"


class CloseTableResponse(BaseModel):
    table_number: str
    closed: int


class OrderStatusUpdate(BaseModel):
    status: Optional[str] = Field(
        default=None, pattern="^(new|preparing|ready|served|cancelled)$"
    )
    payment_status: Optional[str] = Field(
        default=None, pattern="^(paid_unverified|verified|unpaid|refunded)$"
    )
    payment_method: Optional[str] = Field(default=None, max_length=20)


# ---- Order item lifecycle --------------------------------------------------

class OrderItem(BaseModel):
    """A single menu item inside an order, with its own lifecycle status."""
    id: int
    order_id: int
    restaurant_id: int
    menu_item_id: Optional[int] = None
    name: str
    price: float = 0.0
    quantity: int = 1
    line_total: float = 0.0
    instructions: str = ""
    serve_order: Optional[int] = None  # 1 = serve first
    status: str  # pending | accepted | preparing | ready | served | cancelled
    previous_status: Optional[str] = None
    cancelled_at: Optional[Any] = None
    cancelled_by: Optional[int] = None
    cancel_reason: Optional[str] = None
    created_at: Any
    updated_at: Any


class ItemStatusUpdate(BaseModel):
    """Staff/chef request to move a single item to a new status."""
    status: str = Field(
        ..., pattern="^(pending|accepted|preparing|ready|served|cancelled)$"
    )
    reason: Optional[str] = Field(default=None, max_length=200)


class ItemCancelRequest(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=200)


class ItemQuantityRequest(BaseModel):
    quantity: int = Field(..., ge=0)


class ItemStatusHistory(BaseModel):
    id: int
    order_item_id: int
    order_id: int
    restaurant_id: int
    from_status: Optional[str] = None
    to_status: str
    changed_by: Optional[int] = None
    changed_by_role: Optional[str] = None
    reason: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)
    created_at: Any


class ItemCancellation(BaseModel):
    id: int
    order_item_id: int
    order_id: int
    restaurant_id: int
    cancelled_by: Optional[int] = None
    cancelled_by_role: Optional[str] = None
    reason: Optional[str] = None
    refund_required: bool = False
    refund_amount: float = 0.0
    refund_status: str = "pending"
    refund_policy: Optional[str] = None
    previous_quantity: int = 1
    new_quantity: int = 0
    created_at: Any


class OrderWithItems(Order):
    """Order enriched with per-item rows and derived overall status."""
    order_items: List[OrderItem] = []


class RefundPolicy(BaseModel):
    mode: str = Field(default="proportional", pattern="^(proportional|full_per_item|none)$")
    prepaid_full_refund: bool = True
    postpaid_no_charge: bool = True


class RefundPolicyUpdate(BaseModel):
    restaurant: str = Field(default="demo", max_length=64)
    mode: str = Field(..., pattern="^(proportional|full_per_item|none)$")
    prepaid_full_refund: bool = True
    postpaid_no_charge: bool = True


# Extend OrderCreate to carry optional menu_item_id references per line.
class OrderCreate(BaseModel):
    session_id: str
    cart: Optional[List[CartItem]] = None
    order_type: str = Field(default="dine_in", pattern="^(dine_in|takeaway)$")
    # Client-generated ID; resending the same ID returns the first order.
    request_id: Optional[str] = Field(default=None, min_length=8, max_length=64,
                                      pattern="^[A-Za-z0-9_-]+$")
    payment_status: str = Field(
        default="paid_unverified",
        pattern="^(paid_unverified|verified|unpaid)$",
    )


# Extend OrderPlaced to include item statuses for the kitchen.
class OrderPlaced(BaseModel):
    id: int
    order_no: str
    order_type: str = "dine_in"
    customer_name: Optional[str] = None
    status: str
    payment_status: str
    total: float
    currency: str
    items: List[Dict[str, Any]] = []
    order_items: List[Dict[str, Any]] = []


SessionInfo.model_rebuild()


# ---- Manager dashboard ---------------------------------------------------

class ManagerOrder(BaseModel):
    id: int
    invoice_number: Optional[str] = None
    invoice_due: Optional[float] = None
    # False for an order carried onto the screen from another business day.
    in_range: bool = True
    order_no: str
    session_id: Optional[str] = None
    order_type: str = "dine_in"
    table_number: str
    customer_name: Optional[str] = None
    zone: Optional[str] = None
    booking_id: Optional[int] = None
    booking_no: Optional[str] = None
    room_number: Optional[str] = None
    items: List[Dict[str, Any]]
    subtotal: float
    tax: float
    total: float
    # Per-kind breakdown {subtotal, tax_rate, tax, total}, excluding cancelled items.
    food: Dict[str, float] = {}
    beverage: Dict[str, float] = {}
    alcohol: Dict[str, float] = {}
    currency: str
    status: str
    payment_status: str
    created_at: Any


class ManagerSessionSettleRequest(BaseModel):
    restaurant: str = Field(default="demo", max_length=64)
    session_id: str = Field(..., min_length=1, max_length=128)
    payment_method: str = Field(default="cash", pattern="^(cash|card|upi|other)$")


class ReceiptProfile(BaseModel):
    """Printed-receipt header fields for an outlet. All optional; blanks are
    simply omitted from the printed receipt."""
    name: str = ""
    subtitle: str = ""
    address: str = ""
    fssai: str = ""
    phone: str = ""
    gstin: str = ""
    footer: str = ""


class ReceiptProfileUpdate(ReceiptProfile):
    """Body for saving a receipt profile. Carries the restaurant slug."""
    restaurant: str = Field(default="demo", max_length=64)


class SecurityEvent(BaseModel):
    """A recorded security event (e.g. a replay attempt) for staff review."""
    id: int
    event_type: str
    session_id: Optional[str] = None
    table_number: Optional[str] = None
    detail: Dict[str, Any] = Field(default_factory=dict)
    client_ip: Optional[str] = None
    created_at: Any


class SecurityStatus(BaseModel):
    """Lightweight monitoring signal staff tooling can poll for alerting."""
    recent_replay_attempts: int = 0
    window_minutes: int = 60
    alert: bool = False  # True when recent attempts exceed the threshold
    events: List[SecurityEvent] = []


class TableZone(BaseModel):
    id: int
    table_number: str
    zone: str


class TableUpsertRequest(BaseModel):
    restaurant: str = Field(default="demo", max_length=64)
    table_number: str = Field(..., min_length=1, max_length=32)
    zone: str = Field(..., min_length=1, max_length=40)


class MenuItemUpsert(BaseModel):
    """Create/edit one dish from the Menu items screen."""
    name: str = Field(min_length=1, max_length=200)
    category: str = Field(min_length=1, max_length=120)
    department: str = Field(min_length=1, max_length=120)
    description: Optional[str] = Field(default=None, max_length=1000)
    price: float = Field(ge=0)


class MenuAvailabilityUpdate(BaseModel):
    available: bool


# ---- Reports -------------------------------------------------------------

class ReportResponse(BaseModel):
    restaurant: str
    date_from: Optional[str] = None
    date_to: Optional[str] = None
    order_count: int
    subtotal: float
    tax: float
    total: float
    currency: str
    # {food|beverage|alcohol: {subtotal, tax, total}}
    by_category: Dict[str, Dict[str, float]] = {}
    by_status: Dict[str, int]
    top_items: List[Dict[str, Any]]


# ---- Crawl ---------------------------------------------------------------

class CrawlResponse(BaseModel):
    restaurant: str
    chunks: int
    menu_items: int
    error: Optional[str] = None


class MenuItemIn(BaseModel):
    """A single structured menu item for JSON ingestion.

    Flexible on field names so hand-written or exported menus both work:
    - price:   ``price_inr`` or ``price``
    - weight:  ``weight_gms`` or ``weight``
    - energy:  ``calories_kcal`` or ``calories``
    Unknown keys (e.g. ``variants``) are ignored.
    """
    model_config = {"extra": "ignore", "populate_by_name": True}

    category: Optional[str] = Field(default=None, max_length=120)
    # Optional (old files have no Department column). Blank -> category.
    department: Optional[str] = None
    name: str = Field(min_length=1, max_length=200)
    description: Optional[str] = None

    @field_validator("department", mode="before")
    @classmethod
    def _clean_department(cls, v: Any) -> Any:
        # Never reject an upload over this optional column: trim, cap, blank->None.
        if v is None:
            return None
        v = " ".join(str(v).split())[:120]
        return v or None

    weight_gms: Optional[float] = Field(
        default=None, validation_alias=AliasChoices("weight_gms", "weight")
    )
    calories_kcal: Optional[float] = Field(
        default=None, validation_alias=AliasChoices("calories_kcal", "calories")
    )
    price_inr: Optional[float] = Field(
        default=None, ge=0,
        validation_alias=AliasChoices("price_inr", "price"),
    )
    # Optional per-zone price overrides, e.g. {"AC": 1350, "VIP": 1500}.
    # Zones not listed fall back to the base price. Empty = base everywhere.
    zone_prices: Dict[str, float] = Field(default_factory=dict)
    # Sold-out toggle. Defaults to available.
    available: bool = True
    # Variants (e.g. portion sizes / protein choices). Not stored as a DB
    # column but included in the embedded RAG sentence so the chatbot can
    # describe the options. Each entry is a free-form dict, e.g.:
    #   [{"label": "Organic", "weight_gms": 217, "calories_kcal": 429}]
    variants: List[Dict[str, Any]] = Field(default_factory=list)


class TableZoneIn(BaseModel):
    """A single table -> zone mapping for JSON ingestion."""
    model_config = {"extra": "ignore"}

    table_number: str = Field(min_length=1, max_length=32)
    zone: str = Field(default="Non-AC", max_length=40)


class MenuJsonIn(BaseModel):
    """Request body for POST /crawl/json.

    Accepts two shapes and normalizes both to a flat ``menu`` list:

    1. Flat::   {"menu": [ {"category": ..., "name": ..., "price_inr": ...} ]}
    2. Nested:: {"categories": [ {"name": ...,
                    "items": [ {"name": ..., "price": ...} ]} ]}

    In the nested form each category name is pushed down onto its items.
    """
    model_config = {"extra": "ignore"}

    menu: List[MenuItemIn] = Field(default_factory=list)
    categories: Optional[List[Dict[str, Any]]] = None
    restaurant: str = Field(default="demo", max_length=64)
    name: str = Field(default="", max_length=120)
    currency: str = Field(default="₹", max_length=8)
    upi_vpa: str = Field(default="", max_length=120)
    upi_name: str = Field(default="", max_length=120)
    # Optional supported-zone list (informational) and table->zone mappings.
    zones: List[str] = Field(default_factory=list)
    tables: List[TableZoneIn] = Field(default_factory=list)
    payment_mode: str = Field(default="prepaid", pattern="^(prepaid|postpaid)$")

    @model_validator(mode="before")
    @classmethod
    def _flatten_categories(cls, data: Any) -> Any:
        """Flatten a nested ``categories`` payload into ``menu`` before parse.

        Also derives a display ``name`` from a top-level ``restaurant`` string
        when the nested export used ``restaurant`` as a human name rather than
        a slug.
        """
        if not isinstance(data, dict):
            return data
        if not data.get("menu") and data.get("categories"):
            flat: List[Dict[str, Any]] = []
            for cat in data.get("categories") or []:
                if not isinstance(cat, dict):
                    continue
                cat_name = cat.get("name") or cat.get("category")
                for it in cat.get("items") or []:
                    if not isinstance(it, dict):
                        continue
                    merged = dict(it)
                    merged.setdefault("category", cat_name)
                    flat.append(merged)
            data = {**data, "menu": flat}
        return data

    @model_validator(mode="after")
    def _require_items(self) -> "MenuJsonIn":
        if not self.menu:
            raise ValueError(
                "No menu items found. Provide a non-empty 'menu' list or a "
                "'categories' list with items."
            )
        return self


SessionInfo.model_rebuild()
