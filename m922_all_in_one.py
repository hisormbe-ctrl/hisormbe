import csv
import json
import math
import os
import threading
import time
from collections import Counter, deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import cv2
import numpy as np

# ==========================================
# 基本設定（必要に応じて変更）
# ==========================================
CAMERA_INDEX = 0                  # 映らない場合は 1 に変更
PORT = 5000                       # Web表示のポート番号
LOG_INTERVAL_SEC = 10             # CSVに記録する間隔（秒）例: 5分なら 300
CSV_PATH = r"G:\マイドライブ\MBE\真空計ログ\vacuum_log.csv"       # Googleドライブ同期フォルダのパスにしてもOK
# 例: CSV_PATH = r"G:\マイドライブ\vacuum_log.csv"

CONFIG_PATH = "m922_ocr_config.json"  # 前回の枠設定をそのまま引き継ぎ
MAX_WEB_POINTS = 5000

# 7セグメント点灯パターン (a:上, b:右上, c:右下, d:下, e:左下, f:左上, g:中央)
SEGMENTS_LOOKUP = {
    (1, 1, 1, 1, 1, 1, 0): "0",
    (0, 1, 1, 0, 0, 0, 0): "1",
    (1, 1, 0, 1, 1, 0, 1): "2",
    (1, 1, 1, 1, 0, 0, 1): "3",
    (0, 1, 1, 0, 0, 1, 1): "4",
    (1, 0, 1, 1, 0, 1, 1): "5",
    (1, 0, 1, 1, 1, 1, 1): "6",
    (0, 0, 1, 1, 1, 1, 1): "6",  # 上棒なし6の保険
    (1, 1, 1, 0, 0, 0, 0): "7",
    (1, 1, 1, 0, 0, 1, 0): "7",  # 左上棒あり7の保険
    (1, 1, 1, 1, 1, 1, 1): "8",
    (1, 1, 1, 1, 0, 1, 1): "9",
    (1, 1, 1, 0, 0, 1, 1): "9",  # 下棒なし9の保険
}

# 自動切り出しした1文字内の判定ゾーン (x1, y1, x2, y2)
SEG_ZONES = [
    (0.25, 0.00, 0.75, 0.18),  # a: 上
    (0.74, 0.18, 1.00, 0.45),  # b: 右上
    (0.74, 0.55, 1.00, 0.82),  # c: 右下
    (0.25, 0.82, 0.75, 1.00),  # d: 下
    (0.00, 0.55, 0.26, 0.82),  # e: 左下
    (0.00, 0.18, 0.26, 0.45),  # f: 左上
    (0.25, 0.42, 0.75, 0.58),  # g: 中央
]

ROI_LABELS = [
    "1/2: Mantissa (e.g. 1.01) -> Drag WIDE & ENTER",
    "2/2: Exponent (e.g. -5)   -> Drag WIDE & ENTER",
]

# Webサーバー共有データ
shared_lock = threading.Lock()
latest_jpeg = None
latest_live_read = "読取中..."


def select_rois(frame):
    """仮数部と指数部の2枠を少し広めに囲む"""
    print("\n=== マウスで2箇所を順番に囲んでください ===")
    print("1回目: 仮数部3桁全体 / 2回目: 指数部1桁のみ（ドラッグ -> Enter）\n")
    rois = []
    for label in ROI_LABELS:
        box = cv2.selectROI(label, frame, fromCenter=False, showCrosshair=True)
        cv2.destroyWindow(label)
        x, y, w, h = [int(v) for v in box]
        if w == 0 or h == 0:
            raise RuntimeError("範囲指定がキャンセルされました。")
        rois.append([x, y, w, h])
    return rois


def save_config(rois, c_val, dilate_px, slant_slider):
    data = {
        "rois": rois,
        "c_val": c_val,
        "dilate_px": dilate_px,
        "slant_slider": slant_slider,
    }
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    print(f"[保存完了] 設定を {CONFIG_PATH} に保存しました。")


def load_config():
    if not os.path.exists(CONFIG_PATH):
        return None
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def preprocess_roi(roi_bgr, c_val, dilate_px, shear):
    """ROIを2値化・傾き補正・ゴミ除去し、文字=白(255)・背景=黒(0)で返す"""
    gray = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2GRAY)
    h, w = gray.shape
    scale = max(1.0, 100.0 / max(1, h))
    gray = cv2.resize(gray, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_CUBIC)
    blurred = cv2.GaussianBlur(gray, (5, 5), 0)

    block_size = max(15, int(gray.shape[0] * 0.6) | 1)
    binary = cv2.adaptiveThreshold(
        blurred, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY_INV, block_size, c_val
    )

    bh, bw = binary.shape
    M = np.float32([[1, shear, -shear * bh / 2.0], [0, 1, 0]])
    deskewed = cv2.warpAffine(binary, M, (bw, bh), borderValue=0)

    if dilate_px > 0:
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (dilate_px * 2 + 1, dilate_px * 2 + 1))
        thick = cv2.morphologyEx(deskewed, cv2.MORPH_CLOSE, kernel)
        thick = cv2.dilate(thick, np.ones((2, 2), np.uint8), iterations=1)
    else:
        thick = deskewed

    # 小数点・マイナス記号・細かいノイズを除去
    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(thick, connectivity=8)
    cleaned = np.zeros_like(thick)
    min_h = int(bh * 0.30)
    max_h = int(bh * 0.98)
    for i in range(1, num_labels):
        comp_h = stats[i, cv2.CC_STAT_HEIGHT]
        comp_area = stats[i, cv2.CC_STAT_AREA]
        if min_h <= comp_h <= max_h and comp_area >= 40:
            cleaned[labels == i] = 255
    return cleaned


def decode_digits_auto(cleaned_bin):
    """枠内で文字の横位置を自動検出し、1文字ずつ7セグ判定する"""
    bh, bw = cleaned_bin.shape
    vis = cv2.cvtColor(cv2.bitwise_not(cleaned_bin), cv2.COLOR_GRAY2BGR)

    # X方向の白ピクセル有無で文字の左右区間を抽出
    col_has_fg = np.any(cleaned_bin > 0, axis=0)
    raw_spans = []
    in_span = False
    start = 0
    for x in range(bw):
        if col_has_fg[x] and not in_span:
            start = x
            in_span = True
        elif not col_has_fg[x] and in_span:
            raw_spans.append([start, x])
            in_span = False
    if in_span:
        raw_spans.append([start, bw])

    # 2px以下のわずかな隙間は同一文字として結合
    spans = []
    for sp in raw_spans:
        if spans and sp[0] - spans[-1][1] <= 2:
            spans[-1][1] = sp[1]
        else:
            spans.append(sp)

    digits = []
    for x1, x2 in spans:
        ys = np.where(cleaned_bin[:, x1:x2] > 0)[0]
        if len(ys) == 0:
            continue
        y1, y2 = int(ys[0]), int(ys[-1]) + 1
        cw, ch = x2 - x1, y2 - y1
        if ch < bh * 0.35 or cw < 3:
            continue

        cv2.rectangle(vis, (x1, y1), (x2 - 1, y2 - 1), (255, 160, 0), 1)

        # 縦に細長い文字は確実に "1"
        if (cw / float(ch)) < 0.38:
            d = "1"
        else:
            patch = cleaned_bin[y1:y2, x1:x2]
            on_bits = []
            for rx1, ry1, rx2, ry2 in SEG_ZONES:
                sx1 = max(0, min(cw - 1, int(rx1 * cw)))
                sx2 = max(sx1 + 1, min(cw, int(rx2 * cw)))
                sy1 = max(0, min(ch - 1, int(ry1 * ch)))
                sy2 = max(sy1 + 1, min(ch, int(ry2 * ch)))
                seg = patch[sy1:sy2, sx1:sx2]
                fill = np.count_nonzero(seg) / float(seg.size)
                is_on = 1 if fill >= 0.28 else 0
                on_bits.append(is_on)
                color = (0, 180, 0) if is_on else (0, 0, 220)
                cv2.rectangle(vis, (x1 + sx1, y1 + sy1), (x1 + sx2, y1 + sy2), color, 1)
            d = SEGMENTS_LOOKUP.get(tuple(on_bits), "?")

        digits.append(d)
        cv2.putText(vis, d, (x1, max(14, y1 - 2)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (200, 0, 0), 1)

    return "".join(digits), vis


def append_csv(timestamp_str, pressure_str, mantissa_str, exp_int):
    csv_dir = os.path.dirname(CSV_PATH)
    if csv_dir:
        os.makedirs(csv_dir, exist_ok=True)
    file_exists = os.path.exists(CSV_PATH)
    with open(CSV_PATH, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if not file_exists:
            writer.writerow(["timestamp", "pressure_pa", "mantissa", "exponent"])
        writer.writerow([timestamp_str, pressure_str, mantissa_str, exp_int])


def load_csv_for_web():
    points = []
    if not os.path.exists(CSV_PATH):
        return {"points": [], "live": latest_live_read, "error": ""}
    try:
        try:
            with open(CSV_PATH, "r", encoding="utf-8-sig") as f:
                rows = list(csv.reader(f))
        except UnicodeDecodeError:
            with open(CSV_PATH, "r", encoding="cp932", errors="replace") as f:
                rows = list(csv.reader(f))

        for row in rows:
            if len(row) < 2:
                continue
            ts = row[0].strip()
            val_str = row[1].strip().replace("Pa", "").replace("pa", "").strip()
            try:
                p = float(val_str)
            except ValueError:
                continue
            if math.isfinite(p) and p > 0:
                points.append({"t": ts, "p": p})

        if len(points) > MAX_WEB_POINTS:
            points = points[-MAX_WEB_POINTS:]

        with shared_lock:
            live = latest_live_read
        return {"points": points, "live": live, "error": ""}
    except Exception as e:
        return {"points": [], "live": latest_live_read, "error": str(e)}


HTML_PAGE = """<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>M-922HG Vacuum Monitor</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.4/dist/chart.umd.min.js"></script>
  <style>
    * { box-sizing: border-box; }
    body {
      background: #0f172a;
      color: #e2e8f0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      margin: 0;
      padding: 16px;
    }
    .container { max-width: 1120px; margin: 0 auto; }
    header {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: baseline;
      gap: 8px;
      margin-bottom: 14px;
    }
    h1 { font-size: 1.25rem; margin: 0; color: #f8fafc; }
    .latest-badge {
      font-size: 1.1rem;
      font-weight: bold;
      color: #4ade80;
      background: #1e293b;
      padding: 6px 12px;
      border-radius: 8px;
      border: 1px solid #334155;
    }
    .grid { display: grid; grid-template-columns: 1fr; gap: 16px; }
    @media (min-width: 900px) { .grid { grid-template-columns: 1fr 1.35fr; } }
    .card {
      background: #1e293b;
      border: 1px solid #334155;
      border-radius: 10px;
      padding: 14px;
    }
    .card-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 8px;
      margin-bottom: 10px;
      font-size: 0.9rem;
      color: #94a3b8;
    }
    .cam-wrap { text-align: center; }
    .cam-wrap img {
      width: 100%;
      max-height: 420px;
      object-fit: contain;
      border-radius: 6px;
      background: #020617;
    }
    .btn-group button {
      background: #334155;
      color: #e2e8f0;
      border: none;
      border-radius: 6px;
      padding: 4px 10px;
      cursor: pointer;
      font-size: 0.8rem;
      margin-left: 4px;
    }
    .btn-group button.active { background: #3b82f6; color: #fff; }
    .chart-box { position: relative; height: 380px; width: 100%; }
    .err { color: #f87171; font-size: 0.85rem; margin-top: 6px; }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <h1>M-922HG Vacuum Monitor</h1>
      <div class="latest-badge" id="latestVal">読込中...</div>
    </header>
    <div class="grid">
      <div class="card">
        <div class="card-header">
          <span>ライブカメラ（5秒更新）</span>
          <span id="camTs">--</span>
        </div>
        <div class="cam-wrap">
          <img id="camImg" src="/snapshot.jpg" alt="M-922HG">
        </div>
      </div>
      <div class="card">
        <div class="card-header">
          <span>真空度ログ（対数グラフ / 10秒更新）</span>
          <div class="btn-group">
            <button data-hours="1">1時間</button>
            <button data-hours="6">6時間</button>
            <button data-hours="24" class="active">24時間</button>
            <button data-hours="0">全期間</button>
          </div>
        </div>
        <div class="chart-box"><canvas id="vacChart"></canvas></div>
        <div class="err" id="errMsg"></div>
      </div>
    </div>
  </div>
  <script>
    let allPoints = [];
    let selectedHours = 24;

    const ctx = document.getElementById("vacChart").getContext("2d");
    const vacChart = new Chart(ctx, {
      type: "line",
      data: {
        labels: [],
        datasets: [{
          label: "Pressure (Pa)",
          data: [],
          borderColor: "#38bdf8",
          backgroundColor: "rgba(56, 189, 248, 0.12)",
          borderWidth: 2,
          pointRadius: 2,
          tension: 0.1
        }]
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        animation: false,
        scales: {
          x: { ticks: { color: "#94a3b8", maxTicksLimit: 7 }, grid: { color: "rgba(148,163,184,0.12)" } },
          y: {
            type: "logarithmic",
            title: { display: true, text: "Pressure (Pa)", color: "#cbd5e1" },
            ticks: { color: "#cbd5e1", maxTicksLimit: 8, callback: (v) => Number(v).toExponential(1) },
            grid: { color: "rgba(148,163,184,0.18)" }
          }
        },
        plugins: {
          legend: { display: false },
          tooltip: { callbacks: { label: (c) => `${Number(c.parsed.y).toExponential(2)} Pa` } }
        }
      }
    });

    function parseTs(ts) {
      const d = Date.parse(ts.replace(/\//g, "-").replace(" ", "T"));
      return Number.isNaN(d) ? null : d;
    }

    function renderChart() {
      let filtered = allPoints;
      if (selectedHours > 0 && allPoints.length > 0) {
        const lastMs = parseTs(allPoints[allPoints.length - 1].t);
        if (lastMs !== null) {
          const cutoff = lastMs - selectedHours * 3600 * 1000;
          filtered = allPoints.filter(pt => {
            const ms = parseTs(pt.t);
            return ms === null || ms >= cutoff;
          });
        }
      }
      vacChart.data.labels = filtered.map(pt => pt.t.replace(/^\d{4}[-\/]/, ""));
      vacChart.data.datasets[0].data = filtered.map(pt => pt.p);
      vacChart.update();
    }

    async function refreshData() {
      try {
        const res = await fetch("/api/data?t=" + Date.now());
        const json = await res.json();
        document.getElementById("errMsg").textContent = json.error ? ("エラー: " + json.error) : "";
        allPoints = json.points || [];
        if (allPoints.length > 0) {
          const last = allPoints[allPoints.length - 1];
          document.getElementById("latestVal").textContent =
            `最新記録: ${Number(last.p).toExponential(2)} Pa (${last.t})`;
        } else {
          document.getElementById("latestVal").textContent = `現在値: ${json.live}`;
        }
        renderChart();
      } catch (e) {
        document.getElementById("errMsg").textContent = "通信エラー: " + e;
      }
    }

    function refreshCamera() {
      document.getElementById("camImg").src = "/snapshot.jpg?t=" + Date.now();
      document.getElementById("camTs").textContent = new Date().toLocaleTimeString("ja-JP");
    }

    document.querySelectorAll(".btn-group button").forEach(btn => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".btn-group button").forEach(b => b.classList.remove("active"));
        btn.classList.add("active");
        selectedHours = Number(btn.dataset.hours);
        renderChart();
      });
    });

    refreshCamera();
    refreshData();
    setInterval(refreshCamera, 5000);
    setInterval(refreshData, 10000);
  </script>
</body>
</html>
"""


class WebHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/snapshot.jpg"):
            with shared_lock:
                data = latest_jpeg
            if data is None:
                self.send_error(503, "Camera initializing")
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return

        if self.path.startswith("/api/data"):
            payload = json.dumps(load_csv_for_web(), ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)
            return

        body = HTML_PAGE.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


def start_web_server():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), WebHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    print(f"[Web起動] http://localhost:{PORT} でカメラとグラフを閲覧できます。")
    return server


def main():
    global latest_jpeg, latest_live_read

    cap = cv2.VideoCapture(CAMERA_INDEX, cv2.CAP_DSHOW)
    if not cap.isOpened():
        cap = cv2.VideoCapture(CAMERA_INDEX)
    if not cap.isOpened():
        print("エラー: USBカメラを開けません。他のアプリがカメラを使っていないか確認してください。")
        return

    for _ in range(10):
        cap.read()
        time.sleep(0.05)

    ret, frame = cap.read()
    if not ret:
        print("エラー: カメラ映像を取得できません。")
        cap.release()
        return

    cfg = load_config()
    if cfg is None:
        rois = select_rois(frame)
        c_val, dilate_px, slant_slider = 12, 2, 30
        save_config(rois, c_val, dilate_px, slant_slider)
    else:
        rois = cfg["rois"]
        c_val = cfg.get("c_val", 12)
        dilate_px = cfg.get("dilate_px", 2)
        slant_slider = cfg.get("slant_slider", 30)
        print(f"設定ファイル {CONFIG_PATH} を読み込みました。")

    server = start_web_server()

    win_name = "M-922HG All-in-One (s:Save, r:Re-select ROI, q:Quit)"
    cv2.namedWindow(win_name)
    cv2.createTrackbar("Sensitivity(C)", win_name, c_val, 40, lambda v: None)
    cv2.createTrackbar("Connect(px)", win_name, dilate_px, 6, lambda v: None)
    cv2.createTrackbar("Slant(20=0)", win_name, slant_slider, 40, lambda v: None)

    recent_readings = deque(maxlen=15)
    last_log_time = time.time()
    last_jpeg_time = 0.0

    print("\n計測＋Web配信を開始しました。")
    print("キー操作: [s] 調整値を保存 / [r] 範囲を再指定 / [q] 終了\n")

    try:
        while True:
            ret, frame = cap.read()
            if not ret:
                time.sleep(0.05)
                continue

            now = time.time()
            # Web配信用のJPEG画像を0.5秒ごとに更新
            if now - last_jpeg_time >= 0.5:
                last_jpeg_time = now
                ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 88])
                if ok:
                    with shared_lock:
                        latest_jpeg = buf.tobytes()

            c_val = max(1, cv2.getTrackbarPos("Sensitivity(C)", win_name))
            dilate_px = cv2.getTrackbarPos("Connect(px)", win_name)
            slant_slider = cv2.getTrackbarPos("Slant(20=0)", win_name)
            shear = (slant_slider - 20) / 100.0

            (mx, my, mw, mh), (ex, ey, ew, eh) = rois
            m_clean = preprocess_roi(frame[my:my + mh, mx:mx + mw], c_val, dilate_px, shear)
            e_clean = preprocess_roi(frame[ey:ey + eh, ex:ex + ew], c_val, dilate_px, shear)

            m_str, m_vis = decode_digits_auto(m_clean)
            e_str, e_vis = decode_digits_auto(e_clean)

            if len(m_str) == 3 and m_str.isdigit() and len(e_str) == 1 and e_str.isdigit() and e_str != "0":
                mantissa_str = f"{m_str[0]}.{m_str[1]}{m_str[2]}"
                exp_int = -int(e_str)
                pressure_str = f"{mantissa_str}e{exp_int:03d}"
                recent_readings.append((pressure_str, mantissa_str, exp_int))
                status_text = f"READ: {pressure_str} Pa"
                status_color = (0, 255, 0)
                with shared_lock:
                    latest_live_read = f"{pressure_str} Pa"
            else:
                status_text = f"RETRY (M='{m_str}', E='{e_str}')"
                status_color = (0, 0, 255)

            vis = frame.copy()
            cv2.rectangle(vis, (mx, my), (mx + mw, my + mh), (255, 200, 0), 2)
            cv2.rectangle(vis, (ex, ey), (ex + ew, ey + eh), (0, 200, 255), 2)
            cv2.putText(vis, status_text, (10, 32),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.85, status_color, 2)

            cv2.imshow(win_name, vis)
            cv2.imshow("Check: Mantissa", m_vis)
            cv2.imshow("Check: Exponent", e_vis)

            # 定期CSV書き込み（多数決）
            if now - last_log_time >= LOG_INTERVAL_SEC:
                last_log_time = now
                ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                if len(recent_readings) >= 3:
                    best, count = Counter(recent_readings).most_common(1)[0]
                    p_str, m_str_b, e_int = best
                    append_csv(ts, p_str, m_str_b, e_int)
                    print(f"[CSV記録] {ts} | {p_str} Pa (一致数: {count}/{len(recent_readings)})")
                else:
                    print(f"[スキップ] {ts} | 有効読取不足 (M='{m_str}', E='{e_str}')")
                recent_readings.clear()

            key = cv2.waitKey(50) & 0xFF
            if key == ord("q"):
                break
            elif key == ord("s"):
                save_config(rois, c_val, dilate_px, slant_slider)
            elif key == ord("r"):
                try:
                    rois = select_rois(frame)
                    save_config(rois, c_val, dilate_px, slant_slider)
                    recent_readings.clear()
                except RuntimeError as e:
                    print(e)
    finally:
        server.shutdown()
        cap.release()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()