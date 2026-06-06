def patch():
    p = 'c:/Users/jan_f/Spyder priv/python/Prosjekter/AI trading bot/supervisor.py'
    with open(p, 'r', encoding='utf-8') as f:
        lines = f.readlines()
    
    out = []
    skip = False
    for line in lines:
        if "# ── GRID / PAUSE" in line and "lukk" in line:
            skip = True
            out.append('            # ── GRID / PAUSE → Beholder posisjon (la TS/SL/TP styre)\n')
            out.append('            elif dec.action in ("GRID", "PAUSE") and current_position["side"] != "NONE":\n')
            out.append('                print(f"  Venter (→ {dec.action}) | {current_position[\'side\']} styres av SL/TP/Trailers")\n')
            continue
        
        if skip:
            if "elif dec.action == \"STOP\":" in line:
                skip = False
                out.append(line)
            continue
            
        if "if args.live and current_position[\"side\"] != \"NONE\":" in line and "_manage_trailing_stop" in "".join(lines):
            # Erstatt live sjekk med generell sjekk (fjern args.live)
            if "manage_trailing_stop" in line or (len(lines)>lines.index(line)+1 and "manage_trailing" in lines[lines.index(line)+1]):
                line = line.replace("args.live and ", "")
        
        if not skip:
            out.append(line)
            
    with open(p, 'w', encoding='utf-8') as f:
        f.writelines(out)

if __name__ == '__main__':
    patch()