#!/usr/bin/env python3
"""Trains the model used by the classifier and saves it in model.joblib.

It always compares a decision tree with a random forest, and saves the one chosen with --model.
The data is synthetic flows plus the flows we recorded in the lab (data/*.csv).

It runs when the qosi-cls image is built (vnfs/cls/Dockerfile), so every classifier
container starts with a model, and again with "vnf.py train" to retrain with lab traffic.

Steps:
  1. load the data (1000 synthetic flows per class + lab flows) and shuffle it
  2. split it: 75 % to train, 25 % kept apart to test (holdout)
  3. train and evaluate a decision tree and a random forest (holdout accuracy, macro F1,
     5-fold cross-validation, time to classify one flow)
  4. train the chosen model (the tree by default) again with ALL the data and save it

Results: tree 99.7 % holdout, ~0.14 ms per flow; forest 99.9 %, ~10 ms per flow.
We kept the tree: almost as accurate, much faster, and it can be printed as rules.
"""
import argparse
import csv
import glob
import json
import os
import random
import time

import joblib
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import accuracy_score, classification_report, confusion_matrix, f1_score
from sklearn.model_selection import StratifiedKFold, cross_val_score, train_test_split
from sklearn.tree import DecisionTreeClassifier, export_text

import synth
from features import FEATURES, MAX_WAIT, WINDOW

HERE = os.path.dirname(os.path.abspath(__file__))
CLASSES = ["voip", "video", "bulk"]


def new_model(kind, seed, depth):
    """Creates an untrained model.
    max_depth: at most this many questions in a row; min_samples_leaf: each final answer
    needs at least this many training flows. Both stop the model from memorising the data."""
    if kind == "tree":
        return DecisionTreeClassifier(max_depth=depth, min_samples_leaf=5, random_state=seed)
    # forest: 100 trees that vote
    return RandomForestClassifier(n_estimators=100, max_depth=depth + 4, min_samples_leaf=2,
                                  random_state=seed)


def load_csv(path):
    """Reads the labelled flows of one csv file (saved by the classifier)."""
    rows = []
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            # the ml flows come from the accuracy tests, so we can't train with them
            if r.get("label") in CLASSES and r.get("mode") != "ml":
                rows.append((r["label"], os.path.basename(path), [float(r[k]) for k in FEATURES]))
    return rows


def load_data(a):
    """Synthetic flows + lab flows, shuffled. Each row is (class, source, features)."""
    rows = []
    if a.synthetic:
        for label, vec in synth.generate(a.synthetic, a.seed):
            rows.append((label, "synthetic", vec))

    files = a.data
    if files is None:
        files = sorted(glob.glob(os.path.join(HERE, "data", "*.csv")))
    for path in files:
        if os.path.exists(path):
            flows = load_csv(path)
            rows += flows
            print(f"loaded {len(flows)} labelled flows from {path}")

    if not rows:
        raise SystemExit("no training data")
    random.Random(a.seed).shuffle(rows)
    return rows


def evaluate(kind, a, X, y, X_train, y_train, X_test, y_test):
    """Trains one model on the 75 % and measures it on the 25 % it never saw."""
    model = new_model(kind, a.seed, a.depth).fit(X_train, y_train)

    # one flow at a time, like the VNF does
    sample = X_test[:200]
    start = time.perf_counter()
    for x in sample:
        model.predict([x])
    us = (time.perf_counter() - start) / len(sample) * 1e6

    pred = model.predict(X_test)
    # cross-validation: split all the data in 5 parts, train 5 times, each time testing on
    # a different part, and take the mean
    folds = StratifiedKFold(n_splits=5, shuffle=True, random_state=a.seed)
    cv = cross_val_score(new_model(kind, a.seed, a.depth), X, y, cv=folds)
    scores = {
        "accuracy": round(accuracy_score(y_test, pred), 4),
        "macro_f1": round(f1_score(y_test, pred, average="macro"), 4),
        "cv_mean": round(cv.mean(), 4),
        "cv_std": round(cv.std(), 4),
        "us_per_flow": round(us, 1),
    }
    return scores, pred


def print_details(y_test, pred, conf, sources):
    """Prints precision/recall/F1 per class, the confusion matrix and the accuracy per data source."""
    print(classification_report(y_test, pred, labels=CLASSES, digits=3))
    print("confusion (rows = true, cols = predicted)")
    print("        " + "".join(f"{c:>8}" for c in CLASSES))
    for c, row in zip(CLASSES, conf):
        print(f"{c:8}" + "".join(f"{v:8}" for v in row))
    for source in sorted(set(sources)):
        hits = [p == t for p, t, s in zip(pred, y_test, sources) if s == source]
        print(f"  holdout {source:26} {sum(hits)}/{len(hits)} = {sum(hits) / len(hits) * 100:.1f}%")


def save(model, path, meta):
    """Saves the model (model.joblib) and its info (model.meta.json)."""
    # write to a temporary file first, the classifier may be reading the old one
    joblib.dump(model, path + ".tmp")
    os.replace(path + ".tmp", path)
    with open(os.path.splitext(path)[0] + ".meta.json", "w") as f:
        json.dump(meta, f, indent=1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", choices=["tree", "forest"], default="tree")
    ap.add_argument("--synthetic", type=int, default=1000, help="synthetic flows per class")
    ap.add_argument("--data", nargs="*", help="csv files with recorded flows")
    ap.add_argument("--out", default=os.path.join(HERE, "model.joblib"))
    ap.add_argument("--depth", type=int, default=6)
    ap.add_argument("--test", type=float, default=0.25, help="part of the data kept for testing")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()

    rows = load_data(a)
    y = [r[0] for r in rows]
    sources = [r[1] for r in rows]
    X = [r[2] for r in rows]
    # 75 % train / 25 % test; stratify keeps the same share of each class in both parts
    X_train, X_test, y_train, y_test, _, test_sources = train_test_split(
        X, y, sources, test_size=a.test, stratify=y, random_state=a.seed)

    if not a.quiet:
        print(f"{len(rows)} flows ({len(X_train)} train / {len(X_test)} holdout)\n")
        print(f"{'model':8} {'holdout acc':>11} {'macro F1':>9} {'5-fold CV acc':>15} {'us/flow':>8}")
    results = {}
    predictions = {}
    for kind in ("tree", "forest"):
        r, predictions[kind] = evaluate(kind, a, X, y, X_train, y_train, X_test, y_test)
        results[kind] = r
        if not a.quiet:
            print(f"{kind:8} {r['accuracy'] * 100:10.1f}% {r['macro_f1']:9.3f} "
                  f"{r['cv_mean'] * 100:8.1f}% ±{r['cv_std'] * 100:4.1f} {r['us_per_flow']:8.0f}")

    pred = predictions[a.model]
    conf = confusion_matrix(y_test, pred, labels=CLASSES)
    if not a.quiet:
        print(f"\nChosen: {a.model}\n")
        print_details(y_test, pred, conf, test_sources)

    # the final model is trained with everything
    final = new_model(a.model, a.seed, a.depth).fit(X, y)
    # how much the model uses each feature
    importance = {f: round(float(v), 4) for f, v in zip(FEATURES, final.feature_importances_)}
    best = results[a.model]
    save(final, a.out, {
        "model": a.model,
        "features": FEATURES,
        "classes": CLASSES,
        "window": WINDOW,
        "max_wait": MAX_WAIT,
        "importance": importance,
        "comparison": results,
        "metrics": {
            **best,
            "train_flows": len(rows),
            "confusion": conf.tolist(),
            "sources": sorted(set(sources)),
            "trained_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        },
    })

    top = sorted(importance.items(), key=lambda kv: -kv[1])
    print("\nFeature importance: " + ", ".join(f"{k} {v:.2f}" for k, v in top if v >= 0.01))
    if a.model == "tree" and not a.quiet:
        print("\nTree:\n" + export_text(final, feature_names=FEATURES))
    print(f"Saved {a.out} ({a.model}, {len(rows)} flows, holdout accuracy {best['accuracy'] * 100:.1f}%, "
          f"CV {best['cv_mean'] * 100:.1f}% ±{best['cv_std'] * 100:.1f})")


if __name__ == "__main__":
    main()
