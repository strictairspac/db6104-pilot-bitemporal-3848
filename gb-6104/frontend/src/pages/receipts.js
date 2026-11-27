import { api } from "../api/workbench.js";
import { receiptSection } from "../components/common/receipts.js";
import { empty, pageHeading } from "../components/common/panel.js";
import { el } from "../utils/dom.js";

export async function receiptsPage(config, user, route) {
  const runs = (await api.runs()).filter(item => item.status === "done");
  const reviewed = await Promise.all(runs.map(async run => ({run, review: await api.review(run.id).catch(() => null)})));
  const signed = reviewed.filter(item => item.review);
  const selected = (route.id && signed.find(item => item.run.id === route.id)?.run) || signed[0]?.run;

  const selector = el("select", {
    "aria-label": "选择已签批次",
    onchange: event => { location.hash = `receipts/${event.target.value}`; },
  }, signed.map(item => el("option", {
    value: item.run.id, selected: selected?.id === item.run.id,
  }, `#${item.run.id} ${item.run.case_title}`)));

  if (!selected) {
    return el("div", {class: "page"},
      pageHeading(config.modules[4] || "回单核销", "按已签批次和航次核对银行回单"),
      empty("还没有已签署的批次。请先完成复算并由复核员签核。"));
  }

  return el("div", {class: "page receipts-page", "data-route": route.id ? `receipts/${route.id}` : "receipts"},
    pageHeading(config.modules[4] || "回单核销", selected.case_title, selector),
    receiptSection(selected, user));
}
