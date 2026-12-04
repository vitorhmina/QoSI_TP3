"""Loads the trained model, and loads it again if the file changes."""
import json
import os


class Model:
    def __init__(self, path):
        self.path = path
        self.mtime = None
        self.clf = None
        self.meta = {}

    @property
    def ok(self):
        return self.clf is not None

    def reload(self):
        """Returns True if a new model was loaded."""
        try:
            mtime = os.stat(self.path).st_mtime_ns
        except OSError:
            self.clf = None
            self.mtime = None
            return False
        if mtime == self.mtime:
            return False

        import joblib
        try:
            self.clf = joblib.load(self.path)
            self.mtime = mtime
        except Exception:
            self.clf = None
            return False

        try:
            with open(os.path.splitext(self.path)[0] + ".meta.json") as f:
                self.meta = json.load(f)
        except (OSError, ValueError):
            self.meta = {}
        return True

    def predict(self, vec):
        """Returns the class and its probability."""
        probs = self.clf.predict_proba([vec])[0]
        best = probs.argmax()
        return str(self.clf.classes_[best]), float(probs[best])

    def describe(self):
        if not self.ok:
            return "no model"
        m = self.meta.get("metrics", {})
        return (f"{self.meta.get('model', '?')}, {m.get('train_flows', '?')} training flows, "
                f"holdout accuracy {m.get('accuracy', 0) * 100:.1f}%")
