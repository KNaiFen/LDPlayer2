import React from "react";
import { AlertTriangle, RotateCw } from "lucide-react";
import { computeOpsErrorBoundaryState, INITIAL_OPS_ERROR_BOUNDARY_STATE } from "./logic";
import type { OpsErrorBoundaryState } from "./types";

type OpsErrorBoundaryProps = {
  children: React.ReactNode;
  resetKey?: string | number;
  title?: string;
  onReset?: () => void;
};

export class OpsErrorBoundary extends React.Component<OpsErrorBoundaryProps, OpsErrorBoundaryState> {
  state: OpsErrorBoundaryState = INITIAL_OPS_ERROR_BOUNDARY_STATE;

  static getDerivedStateFromError(error: unknown): OpsErrorBoundaryState {
    return computeOpsErrorBoundaryState(error);
  }

  componentDidUpdate(prevProps: OpsErrorBoundaryProps) {
    if (this.state.hasError && prevProps.resetKey !== this.props.resetKey) {
      this.setState(INITIAL_OPS_ERROR_BOUNDARY_STATE);
    }
  }

  private handleRetry = () => {
    this.setState(INITIAL_OPS_ERROR_BOUNDARY_STATE);
    this.props.onReset?.();
  };

  render() {
    if (!this.state.hasError) return this.props.children;
    const heading = this.props.title ?? "运维模块渲染异常";
    return (
      <section className="ops-error-boundary" role="alert">
        <div className="ops-error-boundary-inner">
          <div className="ops-error-boundary-head">
            <AlertTriangle size={18} aria-hidden="true" />
            <h2>{heading}</h2>
          </div>
          <p className="ops-error-boundary-message">{this.state.message}</p>
          <p className="ops-error-boundary-hint">异常已隔离在运维页面内，其他功能页签不受影响。</p>
          <div className="ops-error-boundary-actions">
            <button className="secondary-button" type="button" onClick={this.handleRetry}>
              <RotateCw size={14} aria-hidden="true" />
              <span>重试加载</span>
            </button>
          </div>
        </div>
      </section>
    );
  }
}
