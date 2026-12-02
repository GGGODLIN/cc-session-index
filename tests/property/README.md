# 性質測試

用 Hypothesis 隨機產生輸入，守住 2026-12 由性質測試找到並修好的 `ccsi` bug（索引、搜尋、短詞掃描、事件輸出）。

沒有依賴清單，要跑時在 repo 根目錄執行（`HOME` 指向暫存目錄，避免測試碰到正式索引）：

```bash
HOME="$(mktemp -d)" uv run --no-project --python 3.14 --with hypothesis --with pytest python -m pytest -q -p no:cacheprovider tests/property
```

只收修補後全綠的測試；仍紅的沒有收進來：決定不修的「同長度改寫最後一行再追加」、只在區分大小寫檔案系統成立的兩條來源目錄測試，以及判定測試寫錯的一條。
