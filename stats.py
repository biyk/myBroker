import json

with open("securities_db.json", "r", encoding="utf-8") as f:
    db = json.load(f)

print(f"Total tickers: {len(db)}")
total_ideas = sum(len(v["идеи"]) for v in db.values())
print(f"Total ideas: {total_ideas}")

for ticker, data in list(db.items())[:10]:
    print(f"  {ticker}: {len(data['идеи'])} ideas")

if len(db) > 10:
    print(f"  ... and {len(db)-10} more")