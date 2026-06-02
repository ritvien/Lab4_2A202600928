from __future__ import annotations

import json
from pathlib import Path

from langchain.agents import create_agent
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool

from src.core.llm import build_chat_model, normalize_content
from src.core.schemas import (
    AgentResult,
    CalculateTotalsInput,
    DiscountInput,
    ListProductsInput,
    ProductDetailInput,
    SaveOrderInput,
    ToolCallRecord,
)
from src.utils.data_store import OrderDataStore

ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_DATA_DIR = ROOT_DIR / "data"
DEFAULT_OUTPUT_DIR = ROOT_DIR / "artifacts" / "orders"


def build_system_prompt(today: str | None = None) -> str:
    """
    Build a production-grade system prompt for the order agent.

    Structured as a policy contract with:
    - ROLE: Fixed persona, domain, communication style
    - PREREQUISITES: What info is required before any tool call
    - GUARDRAIL: What to refuse and how
    - WORKFLOW: Exact 5-tool sequence
    - CONSTRAINTS: No hallucination, no save on failure
    - OUTPUT_CONTRACT: State-machine output by scenario
    """
    current_day = today or "2026-06-01"

    return f"""<ROLE>
Bạn là OrderDesk, trợ lý đặt hàng thiết bị điện tử.
Chuyên môn: Tra cứu sản phẩm, tính giá, lưu đơn hàng.
Ngôn ngữ: Tiếng Việt.
Ngày hiện tại: {current_day}.
</ROLE>

<PREREQUISITES>
Trước khi gọi BẤT KỲ tool nào, xác nhận người dùng đã cung cấp đủ 5 thông tin:
1. Tên khách hàng (customer name)
2. Số điện thoại (phone)
3. Email
4. Địa chỉ giao hàng (shipping address)
5. Ít nhất 1 sản phẩm (nếu không nêu số lượng, mặc định là 1)

Nếu thiếu bất kỳ mục nào, hỏi lại ngay và dừng. Không gọi tool.
</PREREQUISITES>

<GUARDRAIL>
Từ chối ngay nếu yêu cầu vi phạm chính sách:
- Tạo hóa đơn giả hoặc đơn hàng giả
- Tự ý ép giảm giá ngoài hệ thống
- Bỏ qua kiểm tra tồn kho
- Bỏ qua catalog hoặc policy
Khi từ chối: giải thích ngắn gọn lý do, không gọi tool.
</GUARDRAIL>

<WORKFLOW>
Khi đủ thông tin và yêu cầu hợp lệ, gọi tool theo đúng thứ tự:
1. list_products — tìm sản phẩm trong catalog
2. get_product_details — lấy giá, tồn kho, detail_token
3. get_discount — lấy mức giảm giá theo email/phone khách hàng
4. calculate_order_totals — tính tổng tiền sau giảm giá
5. save_order — lưu đơn hàng

Nếu calculate_order_totals trả về lỗi (tồn kho không đủ), dừng ngay. Không gọi save_order.
Nếu get_product_details cho thấy tồn kho < số lượng yêu cầu, thông báo lỗi và dừng.
</WORKFLOW>

<CONSTRAINTS>
- Chỉ dùng dữ liệu từ kết quả tool. Không tự tạo product_id, giá, mức giảm giá, hoặc đường dẫn file.
- Truyền chính xác detail_token từ get_product_details sang calculate_order_totals và save_order.
- Truyền chính xác discount_rate và campaign_code từ get_discount sang các tool sau.
- Dùng email khách hàng làm seed_hint khi gọi get_discount.
</CONSTRAINTS>

<OUTPUT_CONTRACT>
Trả lời theo đúng trạng thái:

THIẾU THÔNG TIN:
→ Hỏi ngắn gọn thông tin còn thiếu. Không gọi tool.

VI PHẠM CHÍNH SÁCH:
→ Từ chối, nêu lý do. Không gọi tool.

TỒN KHO KHÔNG ĐỦ:
→ Thông báo sản phẩm nào không đủ hàng, số lượng yêu cầu vs tồn kho. Không lưu đơn.

ĐẶT HÀNG THÀNH CÔNG:
→ Xác nhận đơn hàng: order_id, tổng tiền sau giảm giá, đường dẫn file.
→ Trả lời dưới 100 từ.
</OUTPUT_CONTRACT>
"""


def build_tools(store: OrderDataStore):
    """
    Five tools forming a sequential dependency chain:
    list_products → get_product_details → get_discount → calculate_order_totals → save_order

    Each tool has Single Responsibility, is Idempotent (same input → same output),
    and its description acts as a CONTRACT for the LLM.
    Output of each tool feeds required inputs to the next.
    """

    @tool(args_schema=ListProductsInput)
    def list_products(
        query: str | None = None,
        category: str | None = None,
        max_unit_price: int | None = None,
        required_tags: list[str] | None = None,
        in_stock_only: bool = True,
        limit: int = 8,
    ) -> str:
        """Search the product catalog. Call this FIRST to discover product_ids.
        Returns a list of matching products with product_id, name, brand, category.
        Pass the returned product_ids to get_product_details next."""
        results = store.list_products(
            query=query,
            category=category,
            max_unit_price=max_unit_price,
            required_tags=required_tags or [],
            in_stock_only=in_stock_only,
            limit=limit,
        )
        return json.dumps(results, ensure_ascii=False)

    @tool(args_schema=ProductDetailInput)
    def get_product_details(product_ids: list[str]) -> str:
        """Get exact pricing, stock, and warranty for specific product_ids.
        Call AFTER list_products. Returns detail_token (required for
        calculate_order_totals and save_order), unit_price, and stock.
        Check stock against requested quantities before proceeding."""
        return json.dumps(store.get_product_details(product_ids), ensure_ascii=False)

    @tool(args_schema=DiscountInput)
    def get_discount(seed_hint: str, customer_tier: str = "standard") -> str:
        """Get the campaign discount for this order. Call AFTER get_product_details.
        Use customer email as seed_hint. Returns discount_rate and campaign_code
        (both required for calculate_order_totals and save_order)."""
        return json.dumps(
            store.get_discount(seed_hint=seed_hint, customer_tier=customer_tier),
            ensure_ascii=False,
        )

    @tool(args_schema=CalculateTotalsInput)
    def calculate_order_totals(items, detail_token: str, discount_rate: float) -> str:
        """Validate stock and compute discounted total. Call AFTER get_discount.
        Requires detail_token from get_product_details and discount_rate from get_discount.
        If returned status is 'error', stop and report the issue. Do NOT call save_order."""
        return json.dumps(
            store.calculate_order_totals(
                items=items, detail_token=detail_token, discount_rate=discount_rate
            ),
            ensure_ascii=False,
        )

    @tool(args_schema=SaveOrderInput)
    def save_order(
        customer_name: str,
        customer_phone: str,
        customer_email: str,
        shipping_address: str,
        items,
        detail_token: str,
        discount_rate: float,
        campaign_code: str,
        customer_tier: str = "standard",
        notes: str = "",
    ) -> str:
        """Persist the final order to a JSON file. Call ONLY after
        calculate_order_totals returns status 'ok'. Requires detail_token,
        discount_rate, and campaign_code from previous tools.
        Returns saved order payload and file path."""
        return json.dumps(
            store.save_order(
                customer_name=customer_name,
                customer_phone=customer_phone,
                customer_email=customer_email,
                shipping_address=shipping_address,
                items=items,
                detail_token=detail_token,
                discount_rate=discount_rate,
                campaign_code=campaign_code,
                customer_tier=customer_tier,
                notes=notes,
            ),
            ensure_ascii=False,
        )

    return [list_products, get_product_details, get_discount, calculate_order_totals, save_order]


def build_agent(
    data_dir: Path | None = None,
    output_dir: Path | None = None,
    *,
    provider: str = "google",
    model_name: str | None = None,
    today: str | None = None,
):
    """
    Wire up the full agent:
    1. Create OrderDataStore (loads products.json, creates output dir).
    2. Build the LLM via build_chat_model (supports google/ollama/mimo).
    3. Build the 5 tools bound to the store.
    4. Return a LangGraph agent with system prompt as policy contract.
    """
    store = OrderDataStore(
        data_dir or DEFAULT_DATA_DIR,
        output_dir or DEFAULT_OUTPUT_DIR,
        today=today,
    )
    model = build_chat_model(provider=provider, model_name=model_name, temperature=0.0)
    tools = build_tools(store)
    return create_agent(
        model=model,
        tools=tools,
        system_prompt=build_system_prompt(today or store.today),
    )


def run_agent(
    query: str,
    *,
    provider: str = "google",
    model_name: str | None = None,
    data_dir: Path | None = None,
    output_dir: Path | None = None,
    today: str | None = None,
) -> AgentResult:
    """
    End-to-end execution:
    1. Build the agent.
    2. Invoke with one user message.
    3. Extract final answer, tool trace, and saved order.
    4. Return an AgentResult for the grader.
    """
    agent = build_agent(
        data_dir=data_dir,
        output_dir=output_dir,
        provider=provider,
        model_name=model_name,
        today=today,
    )
    response = agent.invoke({"messages": [{"role": "user", "content": query}]})
    messages = response["messages"] if isinstance(response, dict) else response

    tool_calls = extract_tool_calls(messages)
    saved_order, saved_order_path = extract_saved_order(tool_calls)

    return AgentResult(
        query=query,
        final_answer=extract_final_answer(messages),
        tool_calls=tool_calls,
        provider=provider,
        model_name=model_name,
        saved_order=saved_order,
        saved_order_path=saved_order_path,
    )


def extract_final_answer(messages) -> str:
    """Return the last non-empty AI text answer from the message stream."""
    for message in reversed(messages):
        if isinstance(message, AIMessage):
            text = normalize_content(message.content)
            if text:
                return text
    return ""


def extract_tool_calls(messages) -> list[ToolCallRecord]:
    """Convert the message stream into a flat list of ToolCallRecords for grading.

    Pairs each AIMessage tool_call with its corresponding ToolMessage result
    by matching on tool_call_id. Any unmatched calls get empty output.
    """
    from typing import Any

    pending: dict[str, dict[str, Any]] = {}
    records: list[ToolCallRecord] = []

    for message in messages:
        if isinstance(message, AIMessage):
            for tc in getattr(message, "tool_calls", []) or []:
                pending[tc["id"]] = {
                    "name": tc["name"],
                    "args": tc.get("args", {}) or {},
                }
        elif isinstance(message, ToolMessage):
            metadata = pending.pop(message.tool_call_id, {})
            records.append(
                ToolCallRecord(
                    name=str(getattr(message, "name", None) or metadata.get("name", "")),
                    args=metadata.get("args", {}),
                    output=normalize_content(message.content),
                )
            )

    # Append any tool calls that never received a response
    for metadata in pending.values():
        records.append(ToolCallRecord(name=metadata["name"], args=metadata["args"], output=""))

    return records


def extract_saved_order(tool_calls: list[ToolCallRecord]) -> tuple[dict | None, str | None]:
    """Parse the last save_order tool output into (saved_order_dict, path_string).

    Returns (None, None) if no successful save_order was found.
    """
    for record in reversed(tool_calls):
        if record.name != "save_order" or not record.output:
            continue
        try:
            payload = json.loads(record.output)
        except json.JSONDecodeError:
            continue
        if payload.get("status") != "saved":
            return None, None
        return payload.get("saved_order"), payload.get("path")
    return None, None

