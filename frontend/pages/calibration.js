import {can, esc, pollJob} from "../ui.js";
import {
  fetchBouts,
  fetchCalibration,
  fetchSeats,
  restoreReference,
  startCalibration,
  withdrawReference,
} from "../piste-net.js";
import {signed, formData} from "../piste-utils.js";
import {DISABLED_REASON} from "../piste-enums.js";
import {sectionTitle, empty} from "../components/section-title.js";
import {perform, notice} from "../components/actions.js";

function effects(name, items, key, label, scale) {
  return `<section class="effect-section"><h2>${name}</h2><div class="effect-scale" aria-hidden="true">
    <span>−${scale} ms</span><span>0</span><span>+${scale} ms</span></div>
    ${items.map(item => {
      const value = item.effect_ms;
      const from = value >= 0 ? 50 : 50 + value / scale * 50;
      const width = Math.abs(value) / scale * 50;
      return `<div class="effect-row"><span>${esc(label(item[key]))}</span>
        <div class="effect-track"><i class="${value < 0 ? "early" : "late"}"
          style="left:${from}%;width:${width}%"></i></div><b>${signed(value)} ms</b></div>`;
    }).join("")}
  </section>`;
}

function reasonText(reason) {
  return DISABLED_REASON[reason] ?? "入样基准已变动，停用待重算";
}

function disabledBanner(latest, active) {
  if (latest?.status === "disabled") {
    return `<div class="cal-banner is-disabled" role="alert">
      <strong>现行校准已停用</strong>
      <p>${esc(reasonText(latest.disabled_reason))}。重算成功前不得上线；封存计分簿里的原判仍照旧留档。</p>
    </div>`;
  }
  if (!active) {
    return `<div class="cal-banner is-disabled" role="alert">
      <strong>暂无生效校准</strong><p>重算成功并确认未使用撤回基准后，新校准才会发布。</p>
    </div>`;
  }
  return "";
}

function withdrawalPanel(bouts, withdrawals) {
  const manager = can("admin");
  const boutOptions = bouts.map(bout =>
    `<option value="${esc(bout.code)}">${esc(bout.code)} · ${esc(bout.piste)} 号台</option>`).join("");
  const openItems = withdrawals.filter(item => item.corrected_reference_ms === null);
  const restoredItems = withdrawals.filter(item => item.corrected_reference_ms !== null);
  const card = item => {
    const open = item.corrected_reference_ms === null;
    return `<article class="withdrawal-sheet" data-code="${esc(item.bout_code)}" data-touch="${item.touch}">
      <div class="review-ref"><b>${esc(item.bout_code)} 第 ${item.touch} 剑</b>
        <span class="tag ${open ? "" : "locked"}">${open ? "待补录正确基准" : "已补录"}</span></div>
      <p>撤回原因：${esc(item.reason)}</p>
      <p class="muted">撤回：${esc(item.withdrawn_by)} · ${esc(item.withdrawn_at)}</p>
      ${open && manager ? `<form data-restore class="withdrawal-form">
        <label>正确基准时差 ms<input name="corrected_reference_ms" type="number"
          min="-250" max="250" required></label>
        <button type="submit" class="secondary">补录正确基准</button>
        ${notice}
      </form>` : ""}
      ${!open ? `<p class="muted">补录基准 ${signed(item.corrected_reference_ms)} ms ·
        ${esc(item.restored_by)} · ${esc(item.restored_at)}</p>` : ""}
    </article>`;
  };
  return `<section class="withdrawal-panel">
    <h2>计时基准撤回</h2>
    <p class="muted">撤回只停用基准、保留封存原判；用过撤回基准或查不清样本的校准立即停用，重算成功前标明原因。</p>
    ${manager ? `<details class="desk-panel" ${openItems.length ? "" : "open"}><summary>撤回一剑的计时基准</summary>
      <form class="labeled-grid" data-withdraw>
        <label>对阵<select name="bout_code">${boutOptions}</select></label>
        <label>剑号<input name="touch" type="number" min="1" max="30" required></label>
        <label class="withdrawal-reason">撤回依据<textarea name="reason" minlength="4"
          maxlength="400" placeholder="回放组核对结论" required></textarea></label>
        <button type="submit">撤回基准并停用受影响校准</button>
        ${notice}
      </form></details>` : ""}
    <div class="withdrawal-lanes">
      <div><h3>待补录 <span>${openItems.length}</span></h3>
        ${openItems.length ? openItems.map(card).join("") : empty("没有待补录的撤回基准。")}</div>
      <div><h3>已补录留档 <span>${restoredItems.length}</span></h3>
        ${restoredItems.length ? restoredItems.map(card).join("") : empty("补录正确基准后显示在此。")}</div>
    </div>
  </section>`;
}

export async function calibrationPage(root) {
  const [desk, seats, bouts] = await Promise.all([
    fetchCalibration(), fetchSeats(), fetchBouts(),
  ]);
  const names = new Map(seats.map(seat => [seat.code, seat.display_name]));
  const active = desk.active;
  const snapshot = active;
  const scale = snapshot ? Math.max(10, Math.ceil(Math.max(...[...snapshot.seats, ...snapshot.bouts].map(
    item => Math.abs(item.effect_ms))) / 5) * 5) : 10;
  root.innerHTML = `<div class="piste-page">
    ${sectionTitle("席位校准", "以成对的基准观测估计席位和场次的计时偏移。复判席仍按照现场证据独立裁决。")}
    ${disabledBanner(desk.latest, active)}
    <div class="schedule-board"><aside class="desk-column">
      <div class="piste-docket">
        <p>样本配对</p><strong>${snapshot?.sample_count ?? 0} <small>条</small></strong>
        <dl class="cal-metrics"><div><dt>对阵</dt><dd>${snapshot?.bout_count ?? 0}</dd></div>
          <div><dt>拟合 RMSE</dt><dd>${snapshot?.rmse ?? "—"} ms</dd></div>
          <div><dt>全局偏移</dt><dd>${snapshot ? signed(snapshot.intercept_ms) : "—"} ms</dd></div></dl>
        ${active ? '<p class="muted">当前校准生效中</p>' : '<p class="muted">当前无生效校准</p>'}
        ${can("operator", "admin") ? '<button type="button" data-calibrate>重新拟合</button>' : ""}
        ${notice}
      </div>
    </aside><div class="effect-panel">${snapshot
      ? effects("席位偏移", snapshot.seats, "seat_code", key => names.get(key) ?? key, scale)
        + effects("场次偏移", snapshot.bouts, "bout_code", key => key, scale)
        + `<p class="checksum">数据指纹 <code>${esc(snapshot.signature.slice(0, 20))}</code></p>`
      : empty("先录入两场含双席基准的判读，再拟合计时偏移；校准停用期间不会展示旧偏移。")}</div></div>
    ${withdrawalPanel(bouts, desk.withdrawals)}
  </div>`;

  const button = root.querySelector("[data-calibrate]");
  button?.addEventListener("click", async () => {
    const result = await perform(button, root.querySelector(".piste-docket [data-status]"), async () => {
      const {job_id: id} = await startCalibration();
      return pollJob(id);
    });
    if (result) await calibrationPage(root);
  });

  const withdrawForm = root.querySelector("[data-withdraw]");
  withdrawForm?.addEventListener("submit", async event => {
    event.preventDefault();
    const data = formData(withdrawForm);
    const status = withdrawForm.querySelector("[data-status]");
    const ok = await perform(withdrawForm, status, () =>
      withdrawReference(data.bout_code, Number(data.touch), data.reason),
      "基准已撤回，受影响的现行校准已停用。");
    if (ok) await calibrationPage(root);
  });

  root.querySelectorAll("[data-restore]").forEach(form => {
    const sheet = form.closest(".withdrawal-sheet");
    const {code, touch} = sheet.dataset;
    form.addEventListener("submit", async event => {
      event.preventDefault();
      const data = formData(form);
      const status = form.querySelector("[data-status]");
      const ok = await perform(form, status, () =>
        restoreReference(code, Number(touch), Number(data.corrected_reference_ms)),
        "正确基准已补录；重新拟合通过后才会发布新校准。");
      if (ok) await calibrationPage(root);
    });
  });
}
