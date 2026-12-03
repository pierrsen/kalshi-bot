"""
First set analysis on historical ATP data (tennis-data.co.uk).

Question: when the pre-match favorite LOSES the first set, how often do they still
win the match? And how often do they win set 2 (the comeback that usually lets a
2x sell trigger)?

Put the data in a folder named tennis_data, either:
    the Kaggle file atp_tennis.csv ("ATP Tennis 2000 - 20xx Daily Pull" by dissfya), or
    tennis-data.co.uk yearly files (2000.xls ... 2025.xlsx)
Then run:
    python first_set_analysis.py
    python first_set_analysis.py --buy 0.33

Needs: pip install pandas openpyxl xlrd
"""

import argparse
import glob
import os

import pandas as pd

# Odds columns in order of preference. Pinnacle (PS) is the sharpest bookmaker.
ODDS_PAIRS = [("PSW", "PSL"), ("AvgW", "AvgL"), ("B365W", "B365L"), ("CBW", "CBL"),
              ("EXW", "EXL"), ("LBW", "LBL"), ("IWW", "IWL"), ("SBW", "SBL"),
              ("GBW", "GBL"), ("UBW", "UBL"), ("SJW", "SJL")]

BUCKETS = [0.50, 0.60, 0.65, 0.70, 0.75, 0.80, 0.85, 0.90, 1.01]


def load_kaggle_csv(path) -> pd.DataFrame:
    """Reads the Kaggle 'ATP Tennis 2000 - 20xx Daily Pull' file (atp_tennis.csv) into the
    same columns as the tennis-data.co.uk files: Date, Best of, Comment, W1, L1, W2, L2,
    AvgW, AvgL."""
    k = pd.read_csv(path)
    rows = []
    for _, r in k.iterrows():
        score = str(r.get("Score", ""))
        sets = []
        for part in score.split():
            nums = part.split("-")
            try:
                a, b = int(nums[0][:2]), int(nums[1][:2])  # '7-6(5)' -> 7, 6
            except (ValueError, IndexError):
                continue
            sets.append((a, b))
        done = len(sets) >= 2 and not any(c.isalpha() for c in score)
        left = sum(a > b for a, b in sets)
        right = sum(b > a for a, b in sets)
        if left < right:  # make the left side the match winner
            sets = [(b, a) for a, b in sets]
        winner_is_1 = r.get("Winner") == r.get("Player_1")
        ow, ol = (r.get("Odd_1"), r.get("Odd_2")) if winner_is_1 else (r.get("Odd_2"), r.get("Odd_1"))
        rows.append({
            "Date": r.get("Date"), "Best of": r.get("Best of"),
            "Comment": "Completed" if done and left != right else "Other",
            "W1": sets[0][0] if sets else None, "L1": sets[0][1] if sets else None,
            "W2": sets[1][0] if len(sets) > 1 else None, "L2": sets[1][1] if len(sets) > 1 else None,
            "AvgW": ow, "AvgL": ol,
        })
    return pd.DataFrame(rows)


def load(folder) -> pd.DataFrame:
    frames = []
    for path in sorted(glob.glob(os.path.join(folder, "*.xls*"))):
        df = pd.read_excel(path)
        df["file"] = os.path.basename(path)
        frames.append(df)
    for path in sorted(glob.glob(os.path.join(folder, "*.csv"))):
        df = load_kaggle_csv(path)
        df["file"] = os.path.basename(path)
        frames.append(df)
    if not frames:
        raise SystemExit(f"No data files in {folder}. Put tennis-data .xls/.xlsx files or the "
                         f"Kaggle atp_tennis.csv in that folder.")
    df = pd.concat(frames, ignore_index=True)
    if any(f.endswith(".csv") for f in df["file"]) and any(not f.endswith(".csv") for f in df["file"]):
        print("Note: both Kaggle CSV and tennis-data files found. They overlap, so use one or "
              "the other to avoid counting matches twice.")
    return df


def favorite_prob(row):
    """De-vigged pre-match win chance of the match WINNER, from the best odds pair."""
    for w, l in ODDS_PAIRS:
        ow, ol = row.get(w), row.get(l)
        try:
            ow, ol = float(ow), float(ol)
        except (TypeError, ValueError):
            continue
        if ow > 1 and ol > 1:
            pw, pl = 1 / ow, 1 / ol
            return pw / (pw + pl)
    return None


def prepare(df: pd.DataFrame) -> pd.DataFrame:
    df = df[df["Comment"].astype(str).str.strip().str.lower() == "completed"].copy()
    for c in ("W1", "L1", "W2", "L2"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["W1", "L1", "W2", "L2"])
    df["p_winner"] = df.apply(favorite_prob, axis=1)
    df = df.dropna(subset=["p_winner"])
    df = df[df["p_winner"] != 0.5]

    fav_is_winner = df["p_winner"] > 0.5
    df["fav_prob"] = df["p_winner"].where(fav_is_winner, 1 - df["p_winner"])
    df["fav_won_match"] = fav_is_winner
    # set 1 and 2 from the favorite's side
    df["fav_won_set1"] = (df["W1"] > df["L1"]).where(fav_is_winner, df["L1"] > df["W1"])
    df["fav_won_set2"] = (df["W2"] > df["L2"]).where(fav_is_winner, df["L2"] > df["W2"])
    df["year"] = pd.to_datetime(df["Date"], errors="coerce").dt.year
    df["bucket"] = pd.cut(df["fav_prob"], BUCKETS, right=False,
                          labels=[f"{a * 100:.0f}-{min(b, 1) * 100:.0f}%"
                                  for a, b in zip(BUCKETS, BUCKETS[1:])])
    return df


def table(df: pd.DataFrame, title: str, buy_price: float):
    lost1 = df[~df["fav_won_set1"]]
    rows = []
    for b, g in df.groupby("bucket", observed=True):
        lg = lost1[lost1["bucket"] == b]
        if len(lg) == 0:
            continue
        win = lg["fav_won_match"].mean()
        rows.append({
            "favorite pre-match": b,
            "matches": len(g),
            "fav lost set 1": len(lg),
            "lost set 1 %": f"{len(lg) / len(g) * 100:.0f}%",
            "then won match": f"{win * 100:.1f}%",
            "then won set 2": f"{lg['fav_won_set2'].mean() * 100:.1f}%",
            "fair price": f"{win * 100:.0f}c",
            f"hold ROI at {buy_price * 100:.0f}c": f"{(win / buy_price - 1) * 100:+.0f}%",
        })
    print(f"\n=== {title}")
    print(pd.DataFrame(rows).to_string(index=False))
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="tennis_data", help="folder with tennis-data.co.uk files")
    ap.add_argument("--buy", type=float, default=0.30, help="price you buy at (default 0.30)")
    args = ap.parse_args()

    df = prepare(load(args.data))
    years = df["year"].dropna()
    print(f"{len(df):,} completed ATP matches with odds, {int(years.min())}-{int(years.max())}")

    bo3 = df[df["Best of"] == 3]
    bo5 = df[df["Best of"] == 5]
    table(bo3, "Best of 3 (all non-Slam events, closest to Challenger/ITF)", args.buy)
    table(bo5, "Best of 5 (Grand Slams)", args.buy)

    recent = bo3[bo3["year"] >= years.max() - 4]
    table(recent, f"Best of 3, last 5 years only ({int(years.max()) - 4}-{int(years.max())})",
          args.buy)

    out = "first_set_matches.csv"
    df.to_csv(out, index=False)
    print(f"\nAll matches with computed columns saved to {out}")
    print("fair price = how often the favorite still won. Buying below it has an edge "
          "if holding to the end.\n'then won set 2' is a rough stand-in for the price "
          "bouncing back enough for a 2x sell.")


if __name__ == "__main__":
    main()