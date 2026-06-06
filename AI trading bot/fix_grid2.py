import re

file_path = r"c:\Users\jan_f\Spyder priv\python\Prosjekter\AI trading bot\dashboard.html"
with open(file_path, "r", encoding="utf-8") as f:
    text = f.read()

# Fix grid-template-rows
text = re.sub(r'grid-template-rows:\s*40px\s*30px\s*1fr;', 'grid-template-rows: 46px 40px 30px 1fr;', text)

# Fix class="view active"> class="view active"> error
text = text.replace('class="view active"> class="view active">', 'class="view active">')

# Make sure that both Advanced Chart and UI load smoothly
with open(file_path, "w", encoding="utf-8") as f:
    f.write(text)

print("CSS Grid and syntax fixed")
