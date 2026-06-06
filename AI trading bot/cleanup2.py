import re

file_path = r"c:\Users\jan_f\Spyder priv\python\Prosjekter\AI trading bot\dashboard.html"
with open(file_path, "r", encoding="utf-8") as f:
    html = f.read()

# 1. Clear out duplicate menus
clean_nav = '''      <nav>
        <a id="nav-dashboard" class="nav-item active" onclick="showTab('dashboard')"><i class="fa-solid fa-chart-pie"></i> Dashboard</a>
        <a id="nav-chart" class="nav-item" onclick="showTab('chart')"><i class="fa-solid fa-chart-line"></i> Advanced Chart</a>
        <a id="nav-analysis" class="nav-item" onclick="showTab('analysis')"><i class="fa-solid fa-brain"></i> AI Analysis</a>
        <a id="nav-indicators" class="nav-item" onclick="showTab('indicators')"><i class="fa-solid fa-chart-candlestick"></i> Indicator Ops</a>
        <a id="nav-settings" class="nav-item" onclick="showTab('settings')"><i class="fa-solid fa-gear"></i> Settings</a>
      </nav>'''
html = re.sub(r'<nav>.*?</nav>', clean_nav, html, flags=re.DOTALL)

# 2. Remove any ticker-tape containers entirely before <section id="topbar">
html = re.sub(r'<div class="tradingview-widget-container"[^>]*>.*?</div>\s*(?=<section id="topbar">)', '', html, flags=re.DOTALL)
html = re.sub(r'<div class="tradingview-widget-container__widget"></div>\s*<script type="text/javascript"[^>]+>.*?</script>\s*</div>', '', html, flags=re.DOTALL)

# We will put ONE fresh ticker block right above <section id="topbar">
fresh_ticker = '''    <!-- Ticker Tape -->
    <div class="tradingview-widget-container" style="border-bottom: 1px solid var(--border);">
      <div class="tradingview-widget-container__widget"></div>
      <script type="text/javascript" src="https://s3.tradingview.com/external-embedding/tv-widget-ticker-tape.js" async>
      {
          "symbols": [
              {"proName": "BINANCE:BTCUSDT", "title": "Bitcoin"},
              {"proName": "BINANCE:ETHUSDT", "title": "Ethereum"},
              {"proName": "BINANCE:SOLUSDT", "title": "Solana"},
              {"description": "S&P 500", "proName": "OANDA:SPX500USD"},
              {"description": "Gold", "proName": "OANDA:XAUUSD"}
          ],
          "showSymbolLogo": true,
          "isTransparent": false,
          "displayMode": "adaptive",
          "colorTheme": "dark",
          "locale": "en"
      }
      </script>
    </div>
'''
html = re.sub(r'<section id="topbar">', fresh_ticker + '    <section id="topbar">', html)

# 3. Clean up the Chart div, it might be duplicated
clean_views_start = '''<section id="views">
      <div id="view-chart" class="view" style="height:100%;"><div class="tradingview-widget-container" style="height:100%;width:100%;"><div id="tradingview_1" style="height:100%;"></div></div></div>
      <div id="view-dashboard" class="view active">'''
html = re.sub(r'<section id="views">.*?(<div id="view-dashboard")', clean_views_start, html, flags=re.DOTALL)

# 4. Clean up multiple tv.js script includes at the bottom
tv_script = '''<script type="text/javascript" src="https://s3.tradingview.com/tv.js"></script>
<script type="text/javascript">
new TradingView.widget({
  "autosize": true,
  "symbol": "BINANCE:HYPEUSDT",
  "interval": "15",
  "timezone": "Etc/UTC",
  "theme": "dark",
  "style": "1",
  "locale": "en",
  "enable_publishing": false,
  "backgroundColor": "rgba(11, 14, 22, 1)",
  "gridColor": "rgba(42, 46, 57, 1)",
  "hide_top_toolbar": false,
  "hide_legend": false,
  "save_image": false,
  "container_id": "tradingview_1",
  "studies": ["STD;MACD", "STD;Bollinger_Bands"]
});
</script>
</body>'''

html = re.sub(r'<script type="text/javascript" src="https://s3\.tradingview\.com/tv\.js"></script>.*?(</body>)', "", html, flags=re.DOTALL)

html = html.replace('</body>', tv_script)

with open(file_path, "w", encoding="utf-8") as f:
    f.write(html)
print("DEDUPLICATED")
