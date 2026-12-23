"""啟動 HanStock FastAPI 服務（含 Shioaji 台股即時行情）。"""

import os
import logging
import sys

import uvicorn


# 設定根日誌
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("hanstock.startup")

DEFAULT_SWITCH_INTERVAL_MS = 0.5


def apply_switch_interval() -> None:
    """執行緒切換間隔：Python 預設 5 毫秒，改成 0.5 毫秒（環境變數 HANSTOCK_SWITCH_INTERVAL_MS 可改回）。

    sqlite3 每讀一筆就放開一次執行權（GIL）；背景有一條執行緒一直在算的時候，每一筆都要等滿一個間隔才拿得回來。
    開一檔還原日K 要讀上千筆：本機實測平常 9 毫秒，背景忙的時候 16 秒（2026-12-23 使用者：開 K 線圖有時候很慢）。
    代價是兩條一直在算的執行緒總共慢約 5%。"""
    try:
        value = float(os.getenv("HANSTOCK_SWITCH_INTERVAL_MS", ""))
    except ValueError:
        value = DEFAULT_SWITCH_INTERVAL_MS
    if not 0.05 <= value <= 100:      # 0、負數、nan、太大都不收
        value = DEFAULT_SWITCH_INTERVAL_MS
    sys.setswitchinterval(value / 1000)


if __name__ == "__main__":
    port = int(os.getenv("PORT", os.getenv("HANSTOCK_API_PORT", "8000")))
    host = os.getenv("HANSTOCK_API_HOST", "0.0.0.0")

    apply_switch_interval()
    logger.info("＝＝＝＝ HanStock API 啟動中 ＝＝＝＝")
    logger.info("監聽：http://%s:%d", host, port)
    logger.info("SHIOAJI_QUOTE_ENABLED=%s", os.getenv("SHIOAJI_QUOTE_ENABLED", "true"))
    logger.info("SHIOAJI_SIMULATION=%s", os.getenv("SHIOAJI_SIMULATION", "false"))

    # 確認關鍵環境變數是否存在（不印出值）
    has_api_key = bool(os.getenv("SHIOAJI_API_KEY"))
    has_secret = bool(os.getenv("SHIOAJI_SECRET_KEY"))
    has_ca = bool(os.getenv("SHIOAJI_CA_PATH"))
    logger.info(
        "環境變數檢查: API_KEY=%s, SECRET_KEY=%s, CA_PATH=%s",
        "已設定" if has_api_key else "未設定",
        "已設定" if has_secret else "未設定",
        "已設定" if has_ca else "未設定",
    )

    # 啟動既有 HanStock API；持久化層只保留目前需要的股票行情與主力副圖功能。
    uvicorn.run(
        "persistent_app:app",
        host=host,
        port=port,
        reload=False,
        log_level="info",
    )
