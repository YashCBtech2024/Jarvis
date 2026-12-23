import json

def load(path):
    with open(path) as fh:
        return json.load(fh)

def main():
    rows = load("data.json")
    total = 0
    for row in rows:
        total += row["amount"]
    print(f"total: {total}")

if __name__ == "__main__":
    main()
