// "DB" 탭 — Qdrant/Neo4j 카운트 조회 + 전체 리셋.
// 결과 시각화는 bench-viewer/ 정적 페이지로 이동.
export function buildDashboard(ctx) {
  const statsEl = document.getElementById("db-stats");
  const refreshBtn = document.getElementById("db-refresh-btn");
  const resetBtn = document.getElementById("db-reset-btn");
  const statusEl = document.getElementById("db-status");

  function flash(text, kind) {
    statusEl.textContent = text;
    statusEl.className = "status-line" + (kind ? ` ${kind}` : "");
  }

  function requestStats() {
    statsEl.textContent = "로딩 중…";
    ctx.send({ type: "BENCH_DB_STATS" });
  }

  refreshBtn.addEventListener("click", requestStats);

  resetBtn.addEventListener("click", () => {
    if (!confirm("Qdrant 포인트와 Neo4j 노드/엣지를 모두 비웁니다. 계속할까요?"))
      return;
    flash("DB 비우는 중…", "warn");
    ctx.send({ type: "BENCH_DB_RESET" });
  });

  ctx.subscribe((msg) => {
    if (msg.type === "DB_STATS_RESULT") {
      const d = msg.payload || {};
      if (d.error) {
        statsEl.textContent = `(조회 실패: ${d.error})`;
      } else {
        statsEl.textContent =
          `Qdrant points : ${d.qdrant_points ?? "?"}\n` +
          `Neo4j states  : ${d.neo4j_states ?? "?"}\n` +
          `Neo4j edges   : ${d.neo4j_edges ?? "?"}`;
      }
    } else if (msg.type === "DB_RESET_RESULT") {
      const d = msg.payload || {};
      if (d.error) {
        flash(`실패: ${d.error}`, "error");
      } else {
        flash("✅ 비웠습니다", "ok");
        requestStats();
      }
    }
  });

  // 패널 열리면 1회 자동 조회
  requestStats();
}
