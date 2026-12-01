from urllib.parse import unquote

with open("words.txt", "r", encoding="utf-8") as f:
    lines = [line.strip() for line in f if line.strip()]

words = []
# Parse Wiktionary URLs to extract words
for line in lines:
    if line.startswith("https://sv.wiktionary.org/wiki/"):
        # Extract word from Wiktionary URL and decode UTF-8
        encoded_word = line.split("/wiki/")[-1].split("#")[0]
        word = unquote(encoded_word, encoding="utf-8")
        words.append(word)
    else:
        # Already-converted output ("a, b, c") or plain words: keep them
        words.extend(w.strip() for w in line.split(",") if w.strip())

if not words:
    print("No words found; leaving words.txt unchanged")
    raise SystemExit(1)

with open("words.txt", "w", encoding="utf-8") as f:
    f.write(", ".join(words))

print(f"Fixed up {len(words)} words")
