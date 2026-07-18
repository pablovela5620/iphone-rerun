"""End-to-end tests for the standalone lens-distortion fitter."""

import json
import math
from pathlib import Path
import subprocess
import sys


def test_synthetic_brown_lut_recovers_coefficients() -> None:
    """The public self-test mode recovers a known Brown radial model."""
    result: subprocess.CompletedProcess[str] = subprocess.run(
        [sys.executable, "scripts/fit_lens_distortion.py", "--self-test"],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert "SELF-TEST PASS" in result.stdout
    assert Path("scripts/fit_lens_distortion.py").is_file()


def test_console_log_produces_markdown_and_json_reports(tmp_path: Path) -> None:
    """A strong paired LUT composes on its distinct domains and fits corrected to distorted."""
    reference_radius_px: float = 2_500.0
    fx_px: float = 1_900.0
    k1: float = -0.06

    def corrected_to_distorted(corrected_radius_px: float) -> float:
        corrected_normalized: float = corrected_radius_px / fx_px
        return corrected_radius_px * (1.0 + k1 * corrected_normalized**2)

    def distorted_to_corrected(distorted_radius_px: float) -> float:
        lower_px: float = distorted_radius_px
        upper_px: float = fx_px / math.sqrt(-3.0 * k1)
        for _ in range(80):
            midpoint_px: float = (lower_px + upper_px) / 2.0
            if corrected_to_distorted(midpoint_px) < distorted_radius_px:
                lower_px = midpoint_px
            else:
                upper_px = midpoint_px
        return (lower_px + upper_px) / 2.0

    corrected_maximum_px: float = distorted_to_corrected(reference_radius_px)
    lens_lut: list[float] = []
    inverse_lut: list[float] = []
    for index in range(257):
        distorted_radius_px: float = reference_radius_px * index / 256
        corrected_radius_px: float = distorted_to_corrected(distorted_radius_px)
        lens_lut.append(0.0 if index == 0 else corrected_radius_px / distorted_radius_px - 1.0)

        corrected_radius_px = corrected_maximum_px * index / 256
        distorted_radius_px = corrected_to_distorted(corrected_radius_px)
        inverse_lut.append(0.0 if index == 0 else distorted_radius_px / corrected_radius_px - 1.0)

    payload: dict[str, object] = {
        "device_type": "ultrawide",
        "gdc_enabled": False,
        "gdc_supported": True,
        "intrinsicMatrix": [fx_px, 0.0, 1500.0, 0.0, fx_px, 2000.0, 0.0, 0.0, 1.0],
        "intrinsicMatrixReferenceDimensions": [3000.0, 4000.0],
        "pixelSize": 0.001,
        "lensDistortionCenter": [1500.0, 2000.0],
        "lensDistortionLookupTable": lens_lut,
        "inverseLensDistortionLookupTable": inverse_lut,
    }
    log_path: Path = tmp_path / "device.log"
    output_directory: Path = tmp_path / "fits"
    log_path.write_text(f"2026-07-18 console CALPROBE {json.dumps(payload)}\nCALPROBE DONE\n")

    result: subprocess.CompletedProcess[str] = subprocess.run(
        [
            sys.executable,
            "scripts/fit_lens_distortion.py",
            "--log",
            str(log_path),
            "--out",
            str(output_directory),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    markdown: str = (output_directory / "lens_distortion_fits.md").read_text()
    report: dict[str, object] = json.loads(
        (output_directory / "lens_distortion_fits.json").read_text()
    )
    assert "Apple `lensDistortionLookupTable` maps distorted" in markdown
    assert "inverse_lut_corrected_to_distorted" in markdown
    assert "corrected→distorted" in markdown
    calibrations: object = report["calibrations"]
    assert isinstance(calibrations, list)
    calibration: dict[str, object] = calibrations[0]
    composition: dict[str, object] = calibration["lut_composition"]
    assert composition["selected_hypothesis"] == "documented"
    assert composition["documented"]["forward_then_inverse_max_px"] < 0.1
    assert composition["documented"]["inverse_then_forward_max_px"] < 0.1
    fits: list[dict[str, object]] = calibration["fits"]
    assert len(fits) == 3
    brown3: dict[str, object] = next(fit for fit in fits if fit["model"] == "Brown-Conrady k1..k3")
    assert math.isclose(brown3["coefficients"][0], k1, abs_tol=1e-8)
    assert brown3["max_px"] < 1e-6


def test_inconsistent_pair_falls_back_to_numerical_forward_inversion(tmp_path: Path) -> None:
    """A non-composing pair is reported honestly and fitted on its invertible forward branch."""
    payload: dict[str, object] = {
        "device_type": "ultrawide",
        "gdc_enabled": False,
        "gdc_supported": True,
        "intrinsicMatrix": [100.0, 0.0, 0.0, 0.0, 100.0, 0.0, 0.0, 0.0, 1.0],
        "intrinsicMatrixReferenceDimensions": [60.0, 80.0],
        "lensDistortionCenter": [0.0, 0.0],
        "lensDistortionLookupTable": [0.0, 0.2, 0.2, -1.0 / 3.0, -0.9],
        "inverseLensDistortionLookupTable": [0.0, 0.0, 0.0, 0.0, 0.0],
    }
    log_path: Path = tmp_path / "device.log"
    output_directory: Path = tmp_path / "fits"
    log_path.write_text(f"CALPROBE {json.dumps(payload)}\n")

    result: subprocess.CompletedProcess[str] = subprocess.run(
        [
            sys.executable,
            "scripts/fit_lens_distortion.py",
            "--log",
            str(log_path),
            "--out",
            str(output_directory),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    report: dict[str, object] = json.loads(
        (output_directory / "lens_distortion_fits.json").read_text()
    )
    calibration: dict[str, object] = report["calibrations"][0]
    assert calibration["lut_composition"]["selected_hypothesis"] == "neither"
    assert {
        fit["direction"] for fit in calibration["fits"]
    } == {"numerically_inverted_forward_lut"}
