import re

def patch():
    p = 'c:/Users/jan_f/Spyder priv/python/Prosjekter/AI trading bot/supervisor.py'
    with open(p, 'r', encoding='utf-8') as f:
        code = f.read()

    # Patch _manage_trailing_stop method calls
    code = code.replace(
        'def _manage_trailing_stop(client: BybitClient, args, state: SharedState, current_position: dict) -> None:\n    try:\n        resp = client.get_positions(category=args.category, symbol=args.symbol)\n        pos_list = resp.get("result", {}).get("list", [])',
        '''def _manage_trailing_stop(client: BybitClient, args, state: SharedState, current_position: dict) -> None:
    try:
        if not args.live:
            if current_position["side"] == "NONE": return
            pos = {
                "size": str(current_position["qty"]),
                "avgPrice": str(current_position["entry"]),
                "side": "Buy" if current_position["side"] == "LONG" else "Sell",
                "stopLoss": str(current_position.get("initial_sl_price", 0))
            }
            pos_list = [pos]
        else:
            resp = client.get_positions(category=args.category, symbol=args.symbol)
            pos_list = resp.get("result", {}).get("list", [])'''
    )

    # Patch _update_stop_loss signature + behavior
    code = code.replace(
        'def _update_stop_loss(client: BybitClient, args, new_sl: float) -> None:',
        'def _update_stop_loss(client: BybitClient, args, new_sl: float, current_position: dict) -> None:\n    current_position["initial_sl_price"] = new_sl'
    )

    # Patch the call to _update_stop_loss inside _manage_trailing_stop
    code = code.replace(
        '_update_stop_loss(client, args, round(new_sl_target, 4))',
        '_update_stop_loss(client, args, round(new_sl_target, 4), current_position)'
    )
    code = code.replace(
        '_update_stop_loss(client, args, new_sl)',
        '_update_stop_loss(client, args, new_sl, current_position)'
    )

    with open(p, 'w', encoding='utf-8') as f:
        f.write(code)
    print("Patched trailing stop correctly!")

if __name__ == '__main__':
    patch()