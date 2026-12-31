import notice from "../toolchain/host/notice.txt?raw";

// 满屏免责水印：文字与 IPA 内的共用 toolchain/host/notice.txt；覆盖在内容之上，不拦截鼠标操作
const lines = notice.trim().split(/\r?\n/);
const ROW = 16;
const WIDTH = 1180;

// 两行为一块，第二行错开半个周期，向四周平铺时首尾相接
const row = (x: number, y: number) => `<text x="${x}" y="${y}" textLength="${WIDTH - 16}">${lines.join("　")}</text>`;
const tile = `<svg xmlns="http://www.w3.org/2000/svg" width="${WIDTH}" height="${ROW * 2}">
<g fill="#e6edf7" fill-opacity="0.11" font-family="Yu Gothic UI, Meiryo, sans-serif" font-size="13" font-weight="500">
${row(0, 13)}${row(-WIDTH / 2, ROW + 13)}${row(WIDTH / 2, ROW + 13)}</g></svg>`;

export default function Watermark() {
  return (
    <div className="watermark" lang="ja" role="note" aria-label={lines.join(" ")}>
      <div style={{ backgroundImage: `url("data:image/svg+xml,${encodeURIComponent(tile)}")` }} />
    </div>
  );
}
