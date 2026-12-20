import React from 'react';

interface ErrorBoundaryProps {
  children: React.ReactNode;
}

interface ErrorBoundaryState {
  hasError: boolean;
  errorMessage: string;
}

export class ErrorBoundary extends React.Component<ErrorBoundaryProps, ErrorBoundaryState> {
  constructor(props: ErrorBoundaryProps) {
    super(props);
    this.state = {
      hasError: false,
      errorMessage: '',
    };
  }

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return {
      hasError: true,
      errorMessage: error?.message || '页面渲染时遇到未预期的错误',
    };
  }

  componentDidCatch(error: Error, info: React.ErrorInfo): void {
    console.error('[ErrorBoundary] Uncaught UI error:', error, info.componentStack);
  }

  private handleReload = () => {
    window.location.reload();
  };

  private handleReset = () => {
    this.setState({ hasError: false, errorMessage: '' });
  };

  render() {
    if (this.state.hasError) {
      return (
        <div
          role="alert"
          className="flex h-full w-full items-center justify-center bg-[var(--c-bg)] px-4 text-[var(--c-text)]"
        >
          <div className="w-full max-w-[420px] rounded-[14px] border border-[var(--c-border)] bg-[var(--c-surface)] p-6 text-center shadow-sm">
            <div className="mx-auto mb-3 flex h-10 w-10 items-center justify-center rounded-full bg-[var(--c-error)]/10 text-[18px] font-semibold text-[var(--c-error)]">
              !
            </div>
            <h1 className="text-[16px] font-semibold text-[var(--c-text)]">
              界面出现了一点小状况
            </h1>
            <p className="mt-2 text-[13px] leading-relaxed text-[var(--c-text-2)]">
              {this.state.errorMessage}
            </p>
            <div className="mt-5 flex items-center justify-center gap-2.5">
              <button
                type="button"
                onClick={this.handleReset}
                className="rounded-[8px] border border-[var(--c-border)] bg-[var(--c-bg)] px-3.5 py-1.5 text-[13px] font-medium text-[var(--c-text-2)] transition hover:text-[var(--c-text)]"
              >
                尝试恢复
              </button>
              <button
                type="button"
                onClick={this.handleReload}
                className="rounded-[8px] bg-[var(--c-accent)] px-4 py-1.5 text-[13px] font-medium text-[var(--c-on-accent)] transition hover:bg-[var(--c-accent-hover)]"
              >
                重新加载页面
              </button>
            </div>
          </div>
        </div>
      );
    }

    return this.props.children;
  }
}
