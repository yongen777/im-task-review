import { Component, type ReactNode } from 'react';

export class ErrorBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  render() {
    if (!this.state.failed) return this.props.children;
    return (
      <section role="alert" className="mx-auto my-6 max-w-lg rounded-xl border border-slate-200 bg-white p-6 text-slate-900">
        <h2 className="font-semibold">页面暂时无法显示</h2>
        <p className="mt-2 text-sm text-slate-600">请重试当前页面，也可以刷新后重新加载。</p>
        <div className="mt-4 flex flex-wrap gap-2">
          <button type="button" onClick={() => this.setState({ failed: false })}
            className="rounded-lg bg-blue-600 px-3 py-2 text-sm font-medium text-white">重试</button>
          <button type="button" onClick={() => window.location.reload()}
            className="rounded-lg border border-slate-200 px-3 py-2 text-sm font-medium">刷新页面</button>
        </div>
      </section>
    );
  }
}
