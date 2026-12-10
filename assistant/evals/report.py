"""Summarises eval results and applies the pass thresholds."""
from collections import defaultdict

from .runner import CaseResult


def percentile(values, pct):
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    return values[min(len(values) - 1, max(0, round(pct / 100 * (len(values) - 1))))]


def summarize(results: list[CaseResult], *, min_pass_rate: float, strict_categories: tuple) -> dict:
    by_category = defaultdict(lambda: {'passed': 0, 'total': 0})
    for r in results:
        by_category[r.case.category]['total'] += 1
        by_category[r.case.category]['passed'] += int(r.passed)
    for stats in by_category.values():
        stats['pass_rate'] = round(100 * stats['passed'] / stats['total'], 1)

    total = len(results)
    passed = sum(r.passed for r in results)
    pass_rate = round(100 * passed / total, 1) if total else 0.0
    records = [r.record for r in results]
    judged = [c for r in results for c in r.checks if c.name.startswith('judge')]

    gates = {'overall': {'required': min_pass_rate, 'actual': pass_rate, 'ok': pass_rate >= min_pass_rate}}
    for category in strict_categories:
        stats = by_category.get(category)
        if stats:
            gates[category] = {'required': 100.0, 'actual': stats['pass_rate'], 'ok': stats['passed'] == stats['total']}

    return {
        'cases': total,
        'passed': passed,
        'pass_rate': pass_rate,
        'by_category': dict(sorted(by_category.items())),
        'judge': {
            'run': sum(c.passed is not None for c in judged),
            'skipped': sum(c.passed is None for c in judged),
        },
        'tokens': {
            'input_avg': round(sum(r.input_tokens for r in records) / total) if total else 0,
            'output_avg': round(sum(r.output_tokens for r in records) / total) if total else 0,
        },
        'cost_usd_total': round(sum(r.cost_usd for r in records), 6),
        'ttft_ms': {'p50': percentile([r.ttft_ms for r in records], 50),
                    'p95': percentile([r.ttft_ms for r in records], 95)},
        'latency_ms': {'p50': percentile([r.latency_ms for r in records], 50),
                       'p95': percentile([r.latency_ms for r in records], 95)},
        'gates': gates,
        'ok': all(g['ok'] for g in gates.values()),
        'failures': [
            {
                'id': r.case.id,
                'category': r.case.category,
                'checks': [{'name': c.name, 'detail': c.detail} for c in r.failed_checks],
                'answer': r.record.answer[:500],
            }
            for r in results if not r.passed
        ],
    }


def format_summary(summary: dict) -> str:
    lines = [
        f"Cases: {summary['cases']}   passed: {summary['passed']}   pass rate: {summary['pass_rate']}%",
        '',
        f"{'category':<14} {'passed':>6} {'total':>5} {'rate':>6}",
    ]
    for category, stats in summary['by_category'].items():
        lines.append(f"{category:<14} {stats['passed']:>6} {stats['total']:>5} {stats['pass_rate']:>5}%")
    judge = summary['judge']
    lines += [
        '',
        f"Judge checks: {judge['run']} run, {judge['skipped']} skipped",
        f"Tokens per turn: {summary['tokens']['input_avg']} in, {summary['tokens']['output_avg']} out   "
        f"cost: ${summary['cost_usd_total']:.4f}",
        f"Time to first token: p50 {summary['ttft_ms']['p50']} ms, p95 {summary['ttft_ms']['p95']} ms   "
        f"turn: p50 {summary['latency_ms']['p50']} ms, p95 {summary['latency_ms']['p95']} ms",
        '',
        'Gates:',
    ]
    for name, gate in summary['gates'].items():
        lines.append(f"  {name:<12} {'OK  ' if gate['ok'] else 'FAIL'} {gate['actual']}% (needs {gate['required']}%)")
    if summary['failures']:
        lines += ['', 'Failures:']
        for failure in summary['failures']:
            reasons = '; '.join(f"{c['name']}: {c['detail']}" if c['detail'] else c['name'] for c in failure['checks'])
            lines.append(f"  [{failure['category']}] {failure['id']}: {reasons}")
    return '\n'.join(lines)
