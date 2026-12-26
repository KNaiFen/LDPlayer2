import React, { useEffect, useMemo, useState } from "react";
import { ConfigGuardSection } from "./ConfigGuardSection";
import type { OpsHealthResponse } from "./types";

export function ConfigGuardTab({
  health,
  onOpsChanged,
}: {
  health: OpsHealthResponse | null;
  onOpsChanged?: () => void;
}) {
  const coreIds = useMemo(
    () => Object.keys(health?.cores ?? {}).sort((a, b) => a.localeCompare(b)),
    [health?.cores],
  );
  const [selectedCoreId, setSelectedCoreId] = useState<string>(() => coreIds[0] ?? "");

  useEffect(() => {
    if (coreIds.length === 0) return;
    if (!selectedCoreId || !coreIds.includes(selectedCoreId)) {
      setSelectedCoreId(coreIds[0]);
    }
  }, [coreIds, selectedCoreId]);

  const coreHealth = selectedCoreId ? health?.cores?.[selectedCoreId] ?? null : null;
  const coreOnline = Boolean(coreHealth?.online);

  if (coreIds.length === 0) {
    return (
      <section className="ops-section">
        <div className="ops-empty-state">
          <p>暂无已配置的 Core 节点，请先在设置中配置并连接 Core。</p>
        </div>
      </section>
    );
  }

  return (
    <div className="ops-optimizer">
      <div className="ops-summary-strip ops-optimizer-toolbar">
        <div className="ops-summary-lead">
          <h2 className="ops-section-title">配置守护</h2>
          <label className="ops-inline-core-select">
            <span>目标 Core</span>
            <select
              className="ops-select"
              value={selectedCoreId}
              onChange={(event) => setSelectedCoreId(event.target.value)}
            >
              {coreIds.map((id) => (
                <option key={id} value={id}>{id}</option>
              ))}
            </select>
          </label>
          <span className={`ops-online-chip ${coreOnline ? "is-online" : "is-offline"}`}>
            <span className={`sq ${coreOnline ? "green" : "red"}`} aria-hidden="true" />
            <span>{coreOnline ? "在线" : "离线"}</span>
          </span>
        </div>
      </div>

      <ConfigGuardSection
        coreId={selectedCoreId}
        coreOnline={coreOnline}
        onChanged={onOpsChanged}
      />
    </div>
  );
}
