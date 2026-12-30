"""Offline, explainable nearest-neighbor diagnosis and synthetic evaluation."""

import json
import math
import random
import statistics
from functools import lru_cache


FEATURE_NAMES = (
    'invalid_schema_fraction', 'duplicate_fraction', 'missing_fraction',
    'outlier_fraction', 'freshness_minutes', 'revenue_deviation',
)
LABELS = ('healthy', 'schema_drift', 'duplicate_ids', 'missing_batch',
          'unusual_revenue', 'freshness')
REPAIRABLE = frozenset(LABELS[1:5])
LIMITS = (
    'Trained on synthetic single-fault examples. Quantity violations are outside '
    'the training classes. Mixed faults and unfamiliar orders may be misclassified. '
    'Confidence is a weighted vote, not a calibrated '
    'probability. Contract evidence determines repair eligibility.'
)


def _vector(features):
    values = tuple(float(features.get(name, 0)) for name in FEATURE_NAMES)
    if not all(math.isfinite(value) for value in values):
        raise ValueError('Features must be finite numbers')
    return values


def _examples(seed):
    rng = random.Random(seed)
    train, test = [], []
    for label in LABELS:
        group = []
        for index in range(120):
            # Include weak signals and occasional unrelated measurement noise.
            boundary = rng.random() < 0.12
            values = [abs(rng.gauss(0, 0.006)) for _ in range(4)]
            values.extend([rng.uniform(2, 65), abs(rng.gauss(0, 0.75))])
            if label in REPAIRABLE:
                axis = LABELS.index(label) - 1
                values[axis] = rng.uniform(0.012, 0.055) if boundary else rng.uniform(0.07, 0.65)
                if label == 'unusual_revenue':
                    values[5] = rng.uniform(1, 4) if boundary else rng.uniform(4, 15)
            elif label == 'freshness':
                values[4] = rng.uniform(121, 145) if boundary else rng.uniform(150, 480)
            elif boundary:
                values[4] = rng.uniform(85, 120)
                values[rng.randrange(4)] = rng.uniform(0.01, 0.045)
            group.append({'id': f'{label}-{index:03d}', 'label': label,
                          'features': dict(zip(FEATURE_NAMES, values))})
        rng.shuffle(group)
        train.extend(group[:90])
        test.extend(group[90:])
    return train, test


class KNNDiagnostician:
    """Standardize with training statistics and vote by inverse distance."""

    def __init__(self, k=5):
        if isinstance(k, bool) or not isinstance(k, int) or k < 1:
            raise ValueError('k must be a positive integer')
        self.k = k
        self.training = []

    def fit(self, examples):
        rows = list(examples)
        if not rows:
            raise ValueError('Training examples are required')
        vectors = [_vector(row['features']) for row in rows]
        columns = list(zip(*vectors))
        self.means = tuple(statistics.fmean(column) for column in columns)
        self.scales = tuple(statistics.pstdev(column) or 1.0 for column in columns)
        self.training = [(row['id'], row['label'], self._standardize(vector))
                         for row, vector in zip(rows, vectors)]
        return self

    def _standardize(self, vector):
        return tuple((value - mean) / scale
                     for value, mean, scale in zip(vector, self.means, self.scales))

    def predict(self, features):
        if not self.training:
            raise ValueError('Fit the model before predicting')
        vector = _vector(features)
        standardized = self._standardize(vector)
        ranked = sorted(((math.dist(standardized, point), identifier, label)
                         for identifier, label, point in self.training),
                        key=lambda item: (item[0], str(item[1])))[:self.k]
        votes = {}
        neighbors = []
        for distance, identifier, label in ranked:
            weight = 1.0 / max(distance, 1e-9)
            votes[label] = votes.get(label, 0.0) + weight
            neighbors.append({'id': identifier, 'label': label, 'distance': distance,
                              'weight': weight})
        predicted = max(votes, key=votes.get)
        return {
            'predicted_class': predicted,
            'confidence': votes[predicted] / sum(votes.values()),
            'feature_vector': dict(zip(FEATURE_NAMES, vector)),
            'feature_contributions': dict(zip(FEATURE_NAMES, standardized)),
            'contribution_method': 'Signed standard deviations from the training mean.',
            'nearest_neighbors': neighbors,
            'limitations': LIMITS, 'model_limits': LIMITS,
        }

    diagnose = predict


@lru_cache(maxsize=1)
def _default_model():
    train, _ = _examples(42)
    return KNNDiagnostician().fit(train)


def diagnose_features(features):
    return _default_model().predict(features)


def run_heldout_benchmark(seed=42):
    train, test = _examples(seed)
    model = KNNDiagnostician().fit(train)
    matrix = {label: dict.fromkeys(LABELS, 0) for label in LABELS}
    suggestions = incorrect = 0
    for example in test:
        actual = example['label']
        predicted = model.predict(example['features'])['predicted_class']
        matrix[actual][predicted] += 1
        if predicted in REPAIRABLE:
            suggestions += 1
            incorrect += int(predicted != actual)
    per_class = {}
    for label, row in matrix.items():
        true_positive = row[label]
        predicted_count = sum(other[label] for other in matrix.values())
        precision = true_positive / predicted_count if predicted_count else 0.0
        recall = true_positive / sum(row.values())
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        per_class[label] = {'precision': precision, 'recall': recall, 'f1': f1,
                            'support': sum(row.values())}
    return {
        'seed': seed, 'k': model.k, 'train_ids': [row['id'] for row in train],
        'test_ids': [row['id'] for row in test],
        'train_size': len(train), 'test_size': len(test),
        'per_class': per_class, 'confusion_matrix': matrix,
        'macro_f1': statistics.fmean(scores['f1'] for scores in per_class.values()),
        'false_alarm_rate': 1.0 - per_class['healthy']['recall'],
        'false_repair_suggestion_rate': incorrect / suggestions if suggestions else 0.0,
        'repair_suggestions': suggestions, 'incorrect_repair_suggestions': incorrect,
        'limitations': LIMITS + ' The false repair rate counts incorrect repairable predictions divided by all repairable predictions. No SQL is executed by this benchmark.',
    }


if __name__ == '__main__':
    print(json.dumps(run_heldout_benchmark(), indent=2, allow_nan=False))
