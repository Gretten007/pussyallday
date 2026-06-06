import time
import json
from datetime import datetime
from pathlib import Path

state_file = Path("bot_state.json")
report_file = Path("30_min_rapport.txt")

print("Reporter-agent startet! Venter 30 minutter (1800 sekunder)...")
# time.sleep(1800)  # Venter 30 minutter
for i in range(30):
    print(f"Venter... {30 - i} minutter igjen.")
    time.sleep(60)

try:
    if state_file.exists():
        with open(state_file, "r", encoding="utf-8") as f:
            data = json.load(f)
            
        perf = data.get("performance", {})
        
        report = f"""
========================================
📈 30-MINUTTERS HANDELSRAPPORT 📉
Tidspunkt: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
========================================
Start/Gjeldende Kasse: ${perf.get('equity', 0)}
Aktiv Posisjon:        {perf.get('active_position_side', 'NONE')}
Antall Kontrakter:     {perf.get('active_position_qty', 0)}
Inngangspris:          ${perf.get('active_position_entry', 0):.4f}
Gevinst/Tap (Live PnL):${perf.get('active_position_pnl', 0):.4f}

Statistikk:
- Totale trades:       {perf.get('total_trades', 0)}
- Vinnende trades:     {perf.get('win_trades', 0)}
- Tapende trades:      {perf.get('loss_trades', 0)}
- Realisert total PnL: ${perf.get('total_pnl', 0):.4f}
========================================
Analysen ble utført helt automatisk av Reporter-agenten.
"""
        with open(report_file, "w", encoding="utf-8") as rf:
            rf.write(report.strip())
            
        print(f"\n✅ Rapport generert og lagret som {report_file.name}")
    else:
        print("Fant ikke bot_state.json")
except Exception as e:
    print(f"Feil ved generering av rapport: {e}")
