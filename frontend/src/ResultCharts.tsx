import type { ResultChart } from './api';

export function ResultCharts({ charts }: { charts?: ResultChart[] }) {
  if (!Array.isArray(charts)) return null;
  return <>{charts?.map((chart, index) => {
    if (!chart || !Array.isArray(chart.points) || typeof chart.title !== 'string' || typeof chart.unit !== 'string' ||
        chart.points.some(point => !point || typeof point.label !== 'string' || typeof point.value !== 'string' ||
          !/^-?\d{1,28}(\.\d{1,6})?$/.test(point.value))) return null;
    const points = chart.points;
    const values = points.map(point => Number(point.value));
    if (!points.length || points.length > 24 || values.some(value => !Number.isFinite(value)) ||
        !['bar', 'line'].includes(chart.type)) return null;
    const low = Math.min(0, ...values), high = Math.max(0, ...values);
    const span = high - low || 1;
    const left = 44, right = 594, top = 20, bottom = 210;
    const y = (value: number) => bottom - (value - low) / span * (bottom - top);
    const x = (i: number) => left + (i + 0.5) * (right - left) / points.length;
    const width = Math.min(65, (right - left) / points.length * 0.65);
    return <figure className="result-chart" key={index}>
      <figcaption>{chart.title} <small>{chart.unit}</small></figcaption>
      <svg viewBox="0 0 640 250" aria-hidden="true">
        <line x1={left} x2={right} y1={y(0)} y2={y(0)} stroke="currentColor" opacity="0.35" />
        <text x={left} y="12" fontSize="10" fill="currentColor">{high.toLocaleString('ru-RU')}</text>
        {chart.type === 'line' && <polyline fill="none" stroke="currentColor" strokeWidth="2"
          points={points.map((_, i) => `${x(i)},${y(values[i])}`).join(' ')} />}
        {points.map((point, i) => <g key={i}>
          <title>{`${point.label}: ${point.value} ${chart.unit}`}</title>
          {chart.type === 'bar'
            ? <rect x={x(i) - width / 2} y={Math.min(y(0), y(values[i]))} width={width}
                height={Math.abs(y(values[i]) - y(0))} fill="currentColor" opacity="0.75" />
            : <circle cx={x(i)} cy={y(values[i])} r="4" fill="currentColor" />}
          <text x={x(i)} y="230" textAnchor="middle" fontSize="10" fill="currentColor">{i + 1}</text>
        </g>)}
      </svg>
      <table>
        <caption>Точные значения графика</caption>
        <thead><tr><th>№</th><th>Показатель</th><th>{chart.unit}</th></tr></thead>
        <tbody>{points.map((point, i) => <tr key={i}><td>{i + 1}</td><td>{point.label}</td><td>{point.value}</td></tr>)}</tbody>
      </table>
    </figure>;
  })}</>;
}
