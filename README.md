# Codex 對話續跑排程

`codex_resume.py` 可以選擇一個或多個本機 Codex 對話，讓它們立即、延後，或等額度重置後依序續跑。程式會透過 systemd 使用者計時器觸發服務，在各對話的專案目錄執行 `codex exec resume`。建立排程後就可以關閉終端機。

## 互動式選單

在已啟用 systemd 的 Linux 或 WSL2 上，進入專案目錄，直接執行以下指令開啟主選單。

```bash
python3 codex_resume.py
```

```text
=== Codex 排程管理 ===
[1] 安排對話續跑
[2] 取消對話續跑排程
[3] 查看排程狀態
[4] 清理已結束的續跑排程
[5] 設定並啟用定期排程
[6] 停用定期排程
[0] 離開
請選擇：
```

輸入選項編號後按 Enter。選項 `5` 需要先備妥 systemd 範本，詳見[定期排程](#定期排程)。

如果續跑的有遇到codex被佔用，可能是被vscode佔用。要用vscode中的reload windows來重置vscode

## 執行環境

- Linux 或已啟用 systemd 的 WSL2。請用平常執行 Codex 的使用者帳號操作。
- Python 3.8 以上。程式只使用標準函式庫，可直接執行 `codex_resume.py`。
- 已安裝並登入的 Codex CLI。`codex` 必須能從 `PATH` 找到，且同一個環境中要有可續跑的 Codex 對話。

執行以下指令確認環境。

```bash
python3 --version
command -v codex
codex login status
systemctl --user show-environment >/dev/null
```

macOS 可用 `python3 codex_resume.py --help` 查看參數。建立和管理排程需在 Linux 或 WSL2 上操作。

## 安排對話續跑

1. 在主選單輸入 `1`。程式預設列出最近更新的 10 個對話。
2. 輸入 `1` 選一筆、`1,3` 選多筆，或輸入 `2-4` 選一個範圍。`all` 會選取目前列出的全部對話，`q` 會取消。若程式無法確認某個對話的工作目錄，請依提示輸入該專案路徑。
3. 預設自動查詢 Codex 額度。額度可用時會在確認後立即開始，額度用完時會等到重置。若查詢失敗，畫面會請你輸入等待時間，直接按 Enter 會使用 `5h`。
4. 輸入續跑指令，或按 Enter 使用預設指令，請 Codex 接著完成尚未完成的工作。
5. 如果希望執行途中遇到額度不足時自動重試，在重試提示輸入 `y`。成功重排後，會從遇到額度不足的對話接續，跳過已成功的對話。
6. 核對開始時間、對話順序和續跑指令，輸入 `y` 建立排程。畫面會顯示排程名稱和查看日誌的指令。

### 手動指定時間或顯示筆數

以下指令會直接進入對話選擇，接著仍會請你確認指令、重試設定和排程。

| 指令 | 用途 |
| --- | --- |
| `python3 codex_resume.py --delay 0` | 確認後立即執行。 |
| `python3 codex_resume.py --delay 30m` | 確認後約 30 分鐘執行。 |
| `python3 codex_resume.py --limit 20` | 顯示最近 20 個對話，並自動查詢額度。 |
| `python3 codex_resume.py --limit 20 --delay 4h30m` | 顯示最近 20 個對話，並在約 4 小時 30 分鐘後執行。 |

等待時間可用 `h`、`m`、`s`，也可以組合使用。純數字以小時為單位，例如 `1.5` 代表 1 小時 30 分鐘。支援的範圍是 `0` 到 365 天。

## 查看、取消與清理

```bash
python3 codex_resume.py --list
```

`--list` 相當於主選單的 `3`，會顯示排程名稱、狀態、已完成的對話數，以及計時器的上次與下次觸發時間。把下方的範例名稱換成清單中的排程名稱，即可查看日誌或取消。

```bash
JOB=codex-resume-20261201-103000-1a2b3c4d
journalctl --user -u "${JOB}.service" -f
```

```bash
python3 codex_resume.py --cancel "$JOB"
```

- 也可以在主選單輸入 `2` 取消排程。輸入 `y` 確認後，若該排程正在執行，該次 Codex 執行也會停止。
- 在主選單輸入 `4`，可移除已結束排程的 systemd 設定並保留歷史紀錄。
- 若排程失敗，後續對話會停止，可用 `journalctl` 查看原因。已成功重排的作業會在 `--list` 顯示下次觸發時間。

## 對話來源與設定位置

| 項目 | 路徑 |
| --- | --- |
| Codex 對話索引 | `${CODEX_HOME:-$HOME/.codex}/session_index.jsonl` |
| Codex SQLite 資料庫 | 預設與對話索引在同一目錄，可用 `CODEX_SQLITE_HOME` 指定資料庫所在目錄。 |
| 續跑排程與歷史狀態 | `${XDG_STATE_HOME:-$HOME/.local/state}/codex-resume/` |
| systemd 使用者設定 | `${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/` |

如果找不到對話，請確認 `CODEX_HOME` 和 `CODEX_SQLITE_HOME` 指到存放對話的目錄。若只能讀取 `session_index.jsonl`，清單可能包含已封存的對話，且選取後需要手動輸入工作目錄。

如果出現 `無法連線至 systemd user manager`，請在要執行排程的使用者環境重跑 `systemctl --user show-environment`。若使用 WSL2，請確認該發行版已啟用 systemd。

## 定期排程

定期排程會請模型回覆 `hi`，用途是啟動額度重置的倒數計時。這個功能需要 `codex-luna-hi.timer` 和 `codex-luna-hi.service` 兩個檔案放在 `codex_resume.py` 的同一個目錄。目前儲存庫缺少這兩個範本，因此啟用時會出現 `找不到排程範本`。

範本備齊後，可從主選單選 `5` 選擇模型並啟用，也可執行 `python3 codex_resume.py --enable-luna` 直接依範本啟用。已啟用的定期排程可透過主選單的 `6` 或 `python3 codex_resume.py --disable-luna` 停用。
