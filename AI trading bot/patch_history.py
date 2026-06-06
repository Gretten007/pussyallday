import sys
import re

path = r'c:\Users\jan_f\Spyder priv\python\Prosjekter\AI trading bot\dashboard.html'
with open(path, 'r', encoding='utf-8') as f:
    content = f.read()

try:
    old_func = re.search(r'function updateTradeHistory\([\s\S]*?\}\n\nfunction updateMarket', content).group(0)
except AttributeError:
    print("Could not find function updateTradeHistory in dashboard.html")
    sys.exit(1)

new_func = '''function updateTradeHistory(history) {
  setText('trade-count', history.length + ' trades');
  const tbody = document.getElementById('trade-history-body');
  const ledgerBody = document.getElementById('ledger-body');
  
  if (!history.length) {
    if (tbody) tbody.innerHTML = '<tr><td colspan="6" style="text-align:center; color:var(--dim); padding:24px;">- Ingen trades ennå -</td></tr>';
    if (ledgerBody) ledgerBody.innerHTML = '<tr><td colspan="6" style="text-align:center; color:var(--dim); padding:40px;">- Venter på historikk -</td></tr>';
    setText('ledger-winrate-hero', '0.0%');
    return;
  }
  
  let wins = 0;
  let closedTrades = 0;
  
  const mapTrade = (trade, isLedger) => {
    const type = trade.type || 'WAIT';
    const badge = type.includes('LONG') ? 'badge-long' : type.includes('SHORT') ? 'badge-short' : 'badge-wait';
    const pnl = trade.pnl;
    const isWin = Number(pnl) >= 0;
    const pnlCell = (pnl === null || pnl === undefined || pnl === "")
      ? '<td style="color:var(--dim); padding:' + (isLedger ? '12px' : '9px 12px') + '">-</td>'
      : '<td style="padding:' + (isLedger ? '12px' : '9px 12px') + '; font-weight:700; color:' + (isWin ? 'var(--green)' : 'var(--red)') + '">' + (isWin ? '+' : '') + fmtMoney(pnl) + '</td>';
    
    return '<tr>' +
      '<td style="color:var(--dim); padding:' + (isLedger ? '12px' : '9px 12px') + '">' + escapeHtml(trade.time || '-') + '</td>' +
      '<td style="padding:' + (isLedger ? '12px' : '9px 12px') + '">HYPE/USDT</td>' +
      '<td style="padding:' + (isLedger ? '12px' : '9px 12px') + '"><span class="badge ' + badge + '">' + type + '</span></td>' +
      '<td style="padding:' + (isLedger ? '12px' : '9px 12px') + '">' + (trade.price ? fmtPrice(trade.price) : '-') + '</td>' +
      '<td style="padding:' + (isLedger ? '12px' : '9px 12px') + '">' + ((trade.exit_price !== undefined) ? fmtPrice(trade.exit_price) : ((trade.qty) ? Number(trade.qty).toFixed(4) : '-')) + '</td>' +
      pnlCell +
      '</tr>';
  };
  
  const rowsReverse = history.slice().reverse();
  
  history.forEach(t => {
      let tPnl = Number(t.pnl);
      if (t.pnl !== null && t.pnl !== undefined && !isNaN(tPnl) && t.pnl !== "") {
          closedTrades++;
          if (tPnl > 0) wins++;
      }
  });
  const wr = closedTrades > 0 ? ((wins / closedTrades) * 100).toFixed(1) + '%' : '0.0%';
  setText('ledger-winrate-hero', wr);

  if (tbody) tbody.innerHTML = rowsReverse.slice(0, 15).map(t => mapTrade(t, false)).join('');
  if (ledgerBody) ledgerBody.innerHTML = rowsReverse.map(t => mapTrade(t, true)).join('');
}

function updateMarket'''

content = content.replace(old_func, new_func)

with open(path, 'w', encoding='utf-8') as f:
    f.write(content)
print('Successfully patched updateTradeHistory')
