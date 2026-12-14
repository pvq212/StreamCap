# StreamCap

自動錄 TikTok 直播的小工具。填入主播的 ID，之後只要開播就會錄下來；一個容器、一個網頁就能用。

> 這個版本（2.x）是從 [ihmily/StreamCap](https://github.com/ihmily/StreamCap) 分支出來後整個重寫的：只支援 TikTok、只提供 Linux 容器版。
> 要其他平台或桌面版，請用上游專案。

## 功能

- **填 ID 就能錄**：`someone`、`@someone`、`https://www.tiktok.com/@someone/live`、`vm.tiktok.com` 短網址都收，加入時會先向 TikTok 確認帳號存在。
- **不用登入**：一般直播不需要 cookie。只有 TikTok 要求登入才看得到的直播（例如年齡限制）才需要，而且 cookie 什麼格式都可以貼，馬上驗證、到期前提醒。
- **斷線幾秒內接回來**：串流中斷時立刻確認主播是否還在播，還在就馬上重連，不會等到下一輪檢查才發現。
- **檔案不會壞**：錄的時候寫 MPEG-TS（隨時中斷都能播），每段錄完再無損轉成 MP4。容器被重啟也只是多一個檔案，沒轉完的下次啟動會接著處理。
- **不會把磁碟寫滿**：剩餘空間低於設定值就停止錄影。
- **輕**：網頁全部不到 50 KB，沒有前端框架；後端只有一個相依套件（aiohttp）加上 ffmpeg。
- **通知（選用）**：Telegram、ntfy。

## 安裝

需要 Docker。

```bash
git clone https://github.com/pvq212/StreamCap.git
cd StreamCap
docker compose up -d --build
```

打開 `http://<主機>:6006`，在最上面輸入 TikTok ID 就開始了。

`docker-compose.yml`：

```yaml
services:
  streamcap:
    build: .
    restart: unless-stopped
    init: true
    stop_grace_period: 40s
    ports:
      - "6006:6006"
    environment:
      TZ: Asia/Taipei
      # STREAMCAP_PASSWORD: change-me
    volumes:
      - ./config:/app/config
      - ./downloads:/app/downloads
      - ./logs:/app/logs
```

### 環境變數

| 變數 | 預設 | 說明 |
|---|---|---|
| `TZ` | `Asia/Taipei` | 檔名與日誌用的時區。請直接寫死，不要寫成 `${TZ:-...}`（會吃到主機的 TZ，常常是 UTC）。 |
| `STREAMCAP_PASSWORD` | 空 | 設了之後，網頁要先輸入密碼才能用。沒設的話，連得到這個埠的人都能操作。 |
| `STREAMCAP_HOSTS` | 空 | 沒設密碼時，網頁只能用 IP、`localhost`、區網名稱（沒有點的主機名、`.local`、`.lan`、`.ts.net` 等）打開。要用其他網域（例如自己的反向代理）就把它列在這裡，逗號分隔；或是直接設密碼。 |
| `PORT` | `6006` | 網頁的埠。 |
| `HOST` | `0.0.0.0` | 監聽的位址。 |
| `STREAMCAP_CONFIG_DIR` | `/app/config` | 設定檔位置。 |
| `STREAMCAP_DOWNLOAD_DIR` | `/app/downloads` | 錄影檔位置。 |
| `STREAMCAP_LOG_DIR` | `/app/logs` | 日誌位置。 |

其他設定（檢查間隔、畫質上限、編碼、分段長度、檔案格式、磁碟保留空間、Proxy、通知）都在網頁的「設定」頁。

## 檔案放哪裡

```
downloads/TikTok/<id>/<id>_2026-12-15_20-00-00.mp4
config/streamcap.json      設定、頻道清單、登入（權限 600）
logs/streamcap.log
```

- 檔名的時間是**這一段開始錄的當地時間**；檔案的修改時間是這一段錄完的時間。
- 還在錄或等著轉檔的檔案副檔名是 `.rec.ts`，處理完會變成 `.mp4`（或 `.ts`）。
- 轉不成 MP4 的片段會保留成 `.ts`，不會被刪。

## 登入（選用）

TikTok 沒有開放給第三方工具用的掃碼登入（實測會被擋），所以還是得貼 cookie，但盡量不麻煩：

1. 用電腦瀏覽器登入 tiktok.com。
2. 用 Cookie-Editor 之類的擴充功能匯出 cookie（JSON、Netscape `cookies.txt` 都可以），或只複製 `sessionid` 的值。
3. 貼到「設定 → 登入 TikTok」。

貼上後會立刻向 TikTok 驗證，並顯示到期日。cookie 只存在 `config/streamcap.json`，只會送給 TikTok，而且只有在匿名看不到串流時才會用到。

## 各種狀況會怎麼處理

| 狀況 | 行為 |
|---|---|
| 主播沒開播 | 依設定的間隔（預設 60 秒）再看一次。 |
| 錄到一半串流斷掉 | 馬上問 TikTok 主播還在不在；還在就重連（通常幾秒），不在就結束這一場。重連的頭一分鐘只試原本的畫質，不會因為主播網路閃一下，後面整場就降成低畫質。 |
| 串流連著但沒有資料 | 30 秒沒有新資料就視為斷線，砍掉重連。 |
| 主播斷線後馬上重開 | 一場結束後的 3 分鐘內每 15 秒看一次。 |
| TikTok 說還在播，但一直收不到畫面 | 持續重試；10 分鐘都沒收到就先結束這一場，回到一般檢查。 |
| 連不上 TikTok（網路問題） | 正在錄的繼續用原本的串流位址重連；檢查則拉長間隔重試。 |
| 被 TikTok 擋（403／429） | 所有頻道一起暫停 1 分鐘，之後先放一個去試；還是被擋就加倍再等，最多 15 分鐘。 |
| 訂閱者限定、付費、需要登入的直播 | 顯示「直播中・無法錄影」和原因；有登入的話會先用登入身分再試一次。 |
| 帳號不存在、改名、被停權 | 顯示「找不到帳號」。原本的 ID 被別人拿去用也不會錄錯人。 |
| 磁碟快滿 | 停止錄影並顯示原因，空間回來後自動恢復。 |
| 設定檔寫不進去（設定所在的磁碟滿了或唯讀） | 照常偵測與錄影，只是新學到的資訊（暱稱、上次開播時間）暫時存不下來。 |
| 容器重啟、當機 | 正在錄的片段保留；下次啟動自動把沒轉完的轉完，然後繼續監看。 |
| 登入過期 | 設定頁與首頁會提示；不影響不需要登入的直播。 |

## 從 1.x 升級

把映像換成這一版、沿用原本的 `config`、`downloads`、`logs` 三個掛載就可以。第一次啟動時會：

- 從 `recordings.json` 帶入 TikTok 頻道（其他平台的略過）；
- 從 `cookies.json` 帶入 TikTok 登入；
- 從 `user_settings.json` 帶入 Proxy 與通知設定。

舊檔案只讀不改，要退回舊版隨時可以。新的設定存在 `config/streamcap.json`。1.x 另外開的影片服務（6007 埠）已經併進主程式，不再需要第二個容器。

## 開發

```bash
pip install -e . ruff
python -m unittest discover -s tests -t .   # 需要 ffmpeg；不會連外
ruff check . && ruff format --check .
python -m streamcap                          # 設定、下載、日誌預設放在目前目錄
```

程式結構：

```
streamcap/
  sources/base.py    直播來源的介面
  sources/tiktok.py  TikTok 的實作
  monitor.py         每個頻道一個工作：檢查 → 錄影 → 再檢查
  recorder.py        ffmpeg 擷取與斷線重連
  postprocess.py     TS → MP4、未完成檔案的復原
  accounts.py        選用的登入
  store.py           設定檔
  web/               API、事件串流與網頁
```

### 加一個直播來源

其他部分都只認 `sources/base.py` 的 `LiveSource` 介面。要支援別的平台：

1. 在 `streamcap/sources/` 加一個模組，實作 `parse`（認出這個平台的 ID／網址）、`url`、`status`（回報是否開播與串流位址）；需要登入的話再實作 `normalize_credential` 和 `account`。
2. 在 `streamcap/sources/__init__.py` 的 `build_sources` 註冊。

## 授權

Apache-2.0，見 [LICENSE](LICENSE)。原始專案：[ihmily/StreamCap](https://github.com/ihmily/StreamCap)。
