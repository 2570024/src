import unittest

from prediction import calibration_for, estimate


class PredictionCalibrationTests(unittest.TestCase):
    def setUp(self):
        self.order = {"quantity": 1000, "dimensions": "210x148x35", "process": "印刷"}
        self.machine = {
            "id": 1,
            "name": "test press",
            "active": 1,
            "status": "稼働可能",
            "processes": "印刷,加工",
            "capacity": 1.0,
            "setup_minutes": 30,
        }

    def test_no_field_actuals_keeps_base_formula(self):
        result = estimate(self.order, [self.machine])[0]
        self.assertEqual(result["net"], result["raw_net"])
        self.assertEqual(result["aux"], result["raw_aux"])
        self.assertEqual(result["calibration_samples"], 0)
        self.assertEqual(result["net_factor"], 1.0)

    def test_small_sample_does_not_calibrate(self):
        records = [self.record(1.8), self.record(0.6)]
        factors, count = calibration_for(1, "印刷", records)
        self.assertEqual(count, 2)
        self.assertEqual(factors["net"], 1.0)
        self.assertEqual(factors["aux"], 1.0)

    def test_median_and_shrinkage_limit_outlier_influence(self):
        records = [self.record(1.2) for _ in range(4)] + [self.record(2.0)]
        factors, count = calibration_for(1, "印刷", records)
        self.assertEqual(count, 5)
        self.assertGreater(factors["net"], 1.0)
        self.assertLessEqual(factors["net"], 1.15)
        self.assertGreaterEqual(factors["net"], 0.85)

    def test_other_process_records_do_not_change_factor(self):
        records = [self.record(1.3, process="加工") for _ in range(20)]
        factors, count = calibration_for(1, "印刷", records)
        self.assertEqual(count, 0)
        self.assertEqual(factors["net"], 1.0)

    def record(self, ratio, process="印刷"):
        return {
            "process": process,
            "machine_id": 1,
            "raw_predicted_net": 10.0,
            "raw_predicted_aux": 2.0,
            "actual_net": 10.0 * ratio,
            "actual_aux": 2.0 * ratio,
        }


if __name__ == "__main__":
    unittest.main()
