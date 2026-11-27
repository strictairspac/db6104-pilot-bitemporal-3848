import { api } from "../../api/workbench.js";
import { errorText, field } from "./fields.js";
import { empty } from "./panel.js";
import { submit } from "../../hooks/submit.js";
import { el } from "../../utils/dom.js";
import { cell, time } from "../../utils/format.js";

const typeText = { payment: "付款", reversal: "冲销" };

function voyageTable(statement) {
  const head = ["航次", "应补（分）", "实付（分）", "未平余额（分）", "留存冲销（分）", "对账状态"];
  return el("div", {class: "table-scroll", tabindex: "0", role: "region", "aria-label": "航次回单对账"},
    el("table", {"data-testid": "voyage-reconciliation"},
      el("thead", {}, el("tr", {}, head.map(text => el("th", {scope: "col"}, text)))),
      el("tbody", {}, statement.voyages.map(row => el("tr", {
        "data-voyage": row.voyage,
        "data-status": row.status,
      }, [
        el("td", {}, row.voyage),
        el("td", {}, cell(row.due_cents)),
        el("td", {}, cell(row.paid_cents)),
        el("td", {}, cell(row.balance_cents)),
        el("td", {}, cell(row.pending_reversal_cents)),
        el("td", {class: `receipt-state receipt-state-${row.status}`}, row.state_cn),
      ])))));
}

function receiptTable(receipts) {
  if (!receipts.length) return empty("暂无回单。分次付款、乱序冲销和重试结果都会在这里留痕。");
  const head = ["回单号", "航次", "类型", "金额（分）", "受理/对账状态", "登记时间"];
  return el("div", {class: "table-scroll", tabindex: "0", role: "region", "aria-label": "回单受理记录"},
    el("table", {"data-testid": "receipt-list"},
      el("thead", {}, el("tr", {}, head.map(text => el("th", {scope: "col"}, text)))),
      el("tbody", {}, receipts.map(item => {
        const result = item.result || {};
        const state = result.state_cn || item.status;
        return el("tr", {"data-receipt-no": item.receipt_no, "data-status": item.status}, [
          el("td", {}, item.receipt_no),
          el("td", {}, item.voyage || result.voyage || "—"),
          el("td", {}, typeText[item.kind] || item.kind || "—"),
          el("td", {}, cell(result.amount_cents ?? "")),
          el("td", {}, state),
          el("td", {}, time(item.created_at)),
        ]);
      }))));
}

function receiptForm(run, onSaved) {
  const voyageOptions = (run.result?.rows || []).map(row => el("option", {
    value: row["航次"],
  }, `${row["航次"]} · ${row["净差（分）"] == null ? "暂缓" : `应补 ${row["净差（分）"]} 分`}`));
  const form = el("form", {id: "receipt-form", "data-testid": "receipt-form"},
    el("div", {class: "form-grid"},
      field("回单号", el("input", {name: "receipt_no", required: true, maxlength: "64", placeholder: "同号重试内容不变"})),
      field("航次", el("select", {name: "voyage", required: true}, voyageOptions)),
      field("回单类型", el("select", {name: "type"},
        el("option", {value: "payment"}, "付款"),
        el("option", {value: "reversal"}, "冲销"))),
      field("金额（分）", el("input", {name: "amount_cents", type: "number", min: "1", step: "1", required: true})),
      field("对应付款单号（冲销可填）", el("input", {name: "payment_no", maxlength: "64", placeholder: "乱序冲销先留存，付款到达后配对"}))),
    errorText(),
    el("button", {type: "submit", "data-testid": "submit-receipt"}, "提交回单核销"));

  submit(form, async values => {
    const body = {
      receipt_no: String(values.get("receipt_no") || "").trim(),
      voyage: String(values.get("voyage") || "").trim(),
      type: values.get("type"),
      amount_cents: Number(values.get("amount_cents")),
    };
    const paymentNo = String(values.get("payment_no") || "").trim();
    if (paymentNo) body.payment_no = paymentNo;
    await api.submitReceipt(run.id, body);
    form.reset();
    await onSaved();
  });
  return form;
}

export function receiptSection(run, user) {
  const status = el("p", {
    class: "reconciliation-summary",
    "data-testid": "reconciliation-status",
    "aria-live": "polite",
  }, "回单对账加载中…");
  const metrics = el("dl", {class: "metrics receipt-metrics"});
  const content = el("div", {"data-testid": "receipt-content"});
  const issue = errorText();
  const sectionNode = el("section", {class: "feature receipt-panel", "data-testid": "receipt-reconciliation"},
    el("div", {class: "section-title-row"}, el("h2", {}, "回单对账"), status),
    issue,
    metrics,
    content);

  async function refresh() {
    issue.textContent = "";
    try {
      const [statement, receipts] = await Promise.all([
        api.reconciliation(run.id), api.receipts(run.id),
      ]);
      status.textContent = statement.settled
        ? `已结清：${statement.settled_count}/${statement.adjustable_count} 个应调航次对平；暂缓 ${statement.held_count} 个`
        : `未结清：${statement.settled_count}/${statement.adjustable_count} 个应调航次对平；暂缓 ${statement.held_count} 个`;
      status.dataset.settled = String(Boolean(statement.settled));
      metrics.replaceChildren(
        ...[
          ["应补合计（分）", statement.total_due_cents],
          ["实付净额（分）", statement.total_paid_cents],
          ["未平余额（分）", statement.total_outstanding_cents],
          ["留存冲销（分）", statement.pending_reversal_cents],
        ].map(([label, value]) => el("div", {}, el("dt", {}, label), el("dd", {}, cell(value)))));
      content.replaceChildren(voyageTable(statement), el("h3", {}, "回单受理记录"), receiptTable(receipts));
    } catch (error) {
      issue.textContent = error.message;
    }
  }

  if (user.role !== "viewer") {
    sectionNode.append(el("h3", {}, "登记银行回单"), receiptForm(run, refresh));
  } else {
    sectionNode.append(el("p", {class: "empty"}, "观察员可查看回单对账；登记回单请使用 operator 或 reviewer 账号。"));
  }
  refresh();
  return sectionNode;
}
