#!/usr/bin/env python3
"""Fit common radial camera models to AVCameraCalibrationData lookup tables."""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
from pathlib import Path
from typing import Any, Callable, Literal, TypeAlias

import numpy as np
from numpy.typing import NDArray
from scipy.optimize import least_squares


FloatArray: TypeAlias = NDArray[np.float64]
RadialModel: TypeAlias = Callable[[FloatArray, FloatArray], FloatArray]
DirectionName: TypeAlias = Literal[
    "inverse_lut_corrected_to_distorted",
    "lens_lut_corrected_to_distorted_swapped",
    "numerically_inverted_forward_lut",
]

COMPOSITION_TOLERANCE_PX: float = 2.0


@dataclass(frozen=True, slots=True)
class CalibrationRecord:
    """One CALPROBE calibration payload."""

    device_type: str
    """Constituent camera name (wide or ultrawide)."""
    gdc_enabled: bool
    """Requested geometric-distortion-correction state."""
    gdc_supported: bool
    """Whether the dual-wide device reports GDC support."""
    intrinsic_matrix_row_major: FloatArray
    """Camera intrinsic matrix as float64, shape (3, 3)."""
    reference_width: float
    """Intrinsic matrix reference width in pixels."""
    reference_height: float
    """Intrinsic matrix reference height in pixels."""
    distortion_center_xy: FloatArray
    """Lens distortion center in pixels, shape (2,)."""
    lens_lut: FloatArray
    """Apple distorted-to-corrected relative magnifications, shape (n,)."""
    inverse_lut: FloatArray
    """Apple corrected-to-distorted relative magnifications, shape (m,)."""


@dataclass(frozen=True, slots=True)
class FitResult:
    """Residual metrics and coefficients for one fitted radial model."""

    direction: DirectionName
    """Semantic interpretation fitted."""
    model: str
    """Human-readable model name."""
    coefficients: list[float]
    """Fitted coefficients in the model's documented order."""
    coefficient_names: list[str]
    """Names defining the coefficient array order."""
    rms_px: float
    """Root-mean-square radial residual at reference resolution."""
    max_px: float
    """Maximum absolute radial residual at reference resolution."""
    pinhole_error_px: float
    """Maximum LUT displacement from a pure pinhole model."""


def _brown3(radius_normalized_n: FloatArray, coefficients_3: FloatArray) -> FloatArray:
    """Map normalized radii through Brown-Conrady radial-only distortion.

    Args:
        radius_normalized_n: Source normalized radii, float64 shape (n,).
        coefficients_3: Brown coefficients [k1, k2, k3], float64 shape (3,).

    Returns:
        Distorted normalized radii, float64 shape (n,).
    """
    radius_squared_n: FloatArray = radius_normalized_n**2
    scale_n: FloatArray = (
        1.0
        + coefficients_3[0] * radius_squared_n
        + coefficients_3[1] * radius_squared_n**2
        + coefficients_3[2] * radius_squared_n**3
    )
    return radius_normalized_n * scale_n


def _brown6_rational(radius_normalized_n: FloatArray, coefficients_6: FloatArray) -> FloatArray:
    """Map normalized radii through the six-coefficient rational Brown model.

    Args:
        radius_normalized_n: Source normalized radii, float64 shape (n,).
        coefficients_6: Numerator then denominator coefficients, float64 shape (6,).

    Returns:
        Distorted normalized radii, float64 shape (n,).
    """
    radius_squared_n: FloatArray = radius_normalized_n**2
    numerator_n: FloatArray = (
        1.0
        + coefficients_6[0] * radius_squared_n
        + coefficients_6[1] * radius_squared_n**2
        + coefficients_6[2] * radius_squared_n**3
    )
    denominator_n: FloatArray = (
        1.0
        + coefficients_6[3] * radius_squared_n
        + coefficients_6[4] * radius_squared_n**2
        + coefficients_6[5] * radius_squared_n**3
    )
    return radius_normalized_n * numerator_n / denominator_n


def _kannala_brandt(radius_normalized_n: FloatArray, coefficients_4: FloatArray) -> FloatArray:
    """Map rectilinear normalized radii through a four-term KB fisheye model.

    Args:
        radius_normalized_n: Rectilinear source radii (tan(theta)), float64 shape (n,).
        coefficients_4: Kannala-Brandt [k1, k2, k3, k4], float64 shape (4,).

    Returns:
        Fisheye normalized radii, float64 shape (n,).
    """
    theta_n: FloatArray = np.arctan(radius_normalized_n)
    theta_squared_n: FloatArray = theta_n**2
    scale_n: FloatArray = (
        1.0
        + coefficients_4[0] * theta_squared_n
        + coefficients_4[1] * theta_squared_n**2
        + coefficients_4[2] * theta_squared_n**3
        + coefficients_4[3] * theta_squared_n**4
    )
    return theta_n * scale_n


def _fit_one_model(
    source_radius_px_n: FloatArray,
    target_radius_px_n: FloatArray,
    fx_px: float,
    direction: DirectionName,
    model: str,
) -> FitResult:
    """Fit one model to a sampled radial mapping.

    Args:
        source_radius_px_n: Source radii in pixels, float64 shape (n,).
        target_radius_px_n: Target radii in pixels, float64 shape (n,).
        fx_px: Horizontal focal length in reference-resolution pixels.
        direction: Mapping interpretation attached to the result.
        model: One of brown3, brown6_rational, or kannala_brandt4.

    Returns:
        Fitted coefficients and pixel-domain residual metrics.
    """
    source_normalized_n: FloatArray = source_radius_px_n / fx_px
    target_normalized_n: FloatArray = target_radius_px_n / fx_px
    model_functions: dict[str, tuple[tuple[str, ...], RadialModel]] = {
        "Brown-Conrady k1..k3": (("k1", "k2", "k3"), _brown3),
        "Brown-Conrady rational k1..k6": (
            ("numerator_k1", "numerator_k2", "numerator_k3", "denominator_k1", "denominator_k2", "denominator_k3"),
            _brown6_rational,
        ),
        "Kannala-Brandt k1..k4": (("k1", "k2", "k3", "k4"), _kannala_brandt),
    }
    coefficient_names: tuple[str, ...]
    model_function: RadialModel
    coefficient_names, model_function = model_functions[model]
    initial_coefficients_n: FloatArray = np.zeros(len(coefficient_names), dtype=np.float64)
    optimization: Any = least_squares(
        lambda coefficients: model_function(source_normalized_n, coefficients) - target_normalized_n,
        initial_coefficients_n,
        method="trf",
        xtol=1e-14,
        ftol=1e-14,
        gtol=1e-14,
        max_nfev=20_000,
    )
    fitted_target_px_n: FloatArray = model_function(source_normalized_n, optimization.x) * fx_px
    residual_px_n: FloatArray = fitted_target_px_n - target_radius_px_n
    return FitResult(
        direction=direction,
        model=model,
        coefficients=[float(value) for value in optimization.x],
        coefficient_names=list(coefficient_names),
        rms_px=float(np.sqrt(np.mean(residual_px_n**2))),
        max_px=float(np.max(np.abs(residual_px_n))),
        pinhole_error_px=float(np.max(np.abs(target_radius_px_n - source_radius_px_n))),
    )


def _distorted_maximum_radius_px(record: CalibrationRecord) -> float:
    """Return the farthest captured-image corner radius in reference pixels."""
    center_x: float = float(record.distortion_center_xy[0])
    center_y: float = float(record.distortion_center_xy[1])
    delta_x: float = max(center_x, record.reference_width - center_x)
    delta_y: float = max(center_y, record.reference_height - center_y)
    return float(np.hypot(delta_x, delta_y))


def _lut_mapping(maximum_radius_px: float, lookup_table_n: FloatArray) -> tuple[FloatArray, FloatArray]:
    """Sample Apple's relative-magnification mapping at every LUT knot."""
    source_radius_px_n: FloatArray = np.linspace(
        0.0, maximum_radius_px, lookup_table_n.size, dtype=np.float64
    )
    target_radius_px_n: FloatArray = source_radius_px_n * (1.0 + lookup_table_n)
    return source_radius_px_n, target_radius_px_n


def _apply_lut(
    radius_px_n: FloatArray, maximum_radius_px: float, lookup_table_n: FloatArray
) -> FloatArray:
    """Apply an Apple LUT with linear interpolation and endpoint clamping."""
    knots_px_n: FloatArray = np.linspace(
        0.0, maximum_radius_px, lookup_table_n.size, dtype=np.float64
    )
    magnification_n: FloatArray = np.interp(radius_px_n, knots_px_n, lookup_table_n)
    return radius_px_n * (1.0 + magnification_n)


def _composition_metrics(
    forward_lut_n: FloatArray,
    inverse_lut_n: FloatArray,
    distorted_maximum_px: float,
) -> dict[str, float]:
    """Measure a distorted-to-corrected LUT and its inverse on their proper domains."""
    forward_mapping: tuple[FloatArray, FloatArray] = _lut_mapping(
        distorted_maximum_px, forward_lut_n
    )
    corrected_maximum_px: float = float(np.max(forward_mapping[1]))
    distorted_radii_px_n: FloatArray = np.linspace(
        0.0, distorted_maximum_px, 2_049, dtype=np.float64
    )
    corrected_radii_px_n: FloatArray = np.linspace(
        0.0, corrected_maximum_px, 2_049, dtype=np.float64
    )
    corrected_from_distorted_px_n: FloatArray = _apply_lut(
        distorted_radii_px_n, distorted_maximum_px, forward_lut_n
    )
    distorted_round_trip_px_n: FloatArray = _apply_lut(
        corrected_from_distorted_px_n, corrected_maximum_px, inverse_lut_n
    )
    distorted_from_corrected_px_n: FloatArray = _apply_lut(
        corrected_radii_px_n, corrected_maximum_px, inverse_lut_n
    )
    corrected_round_trip_px_n: FloatArray = _apply_lut(
        distorted_from_corrected_px_n, distorted_maximum_px, forward_lut_n
    )
    forward_then_inverse_error_px_n: FloatArray = (
        distorted_round_trip_px_n - distorted_radii_px_n
    )
    inverse_then_forward_error_px_n: FloatArray = (
        corrected_round_trip_px_n - corrected_radii_px_n
    )
    return {
        "distorted_maximum_px": distorted_maximum_px,
        "corrected_maximum_px": corrected_maximum_px,
        "forward_then_inverse_rms_px": float(
            np.sqrt(np.mean(forward_then_inverse_error_px_n**2))
        ),
        "forward_then_inverse_max_px": float(
            np.max(np.abs(forward_then_inverse_error_px_n))
        ),
        "inverse_then_forward_rms_px": float(
            np.sqrt(np.mean(inverse_then_forward_error_px_n**2))
        ),
        "inverse_then_forward_max_px": float(
            np.max(np.abs(inverse_then_forward_error_px_n))
        ),
    }


def _round_trip_metrics(record: CalibrationRecord) -> dict[str, Any]:
    """Compare documented and swapped LUT semantics and select the consistent pair."""
    distorted_maximum_px: float = _distorted_maximum_radius_px(record)
    documented: dict[str, float] = _composition_metrics(
        record.lens_lut, record.inverse_lut, distorted_maximum_px
    )
    swapped: dict[str, float] = _composition_metrics(
        record.inverse_lut, record.lens_lut, distorted_maximum_px
    )
    documented_score_px: float = max(
        documented["forward_then_inverse_max_px"],
        documented["inverse_then_forward_max_px"],
    )
    swapped_score_px: float = max(
        swapped["forward_then_inverse_max_px"],
        swapped["inverse_then_forward_max_px"],
    )
    if documented_score_px <= COMPOSITION_TOLERANCE_PX:
        selected_hypothesis: str = "documented"
        selected_score_px: float = documented_score_px
    elif swapped_score_px <= COMPOSITION_TOLERANCE_PX:
        selected_hypothesis = "swapped"
        selected_score_px = swapped_score_px
    else:
        selected_hypothesis = "neither"
        selected_score_px = min(documented_score_px, swapped_score_px)
    return {
        "selected_hypothesis": selected_hypothesis,
        "composition_tolerance_px": COMPOSITION_TOLERANCE_PX,
        "selected_composes_within_tolerance": selected_score_px
        <= COMPOSITION_TOLERANCE_PX,
        "documented": documented,
        "swapped": swapped,
    }


def _fit_record(record: CalibrationRecord, selected_hypothesis: str) -> list[FitResult]:
    """Fit corrected-to-distorted models using the composition-selected inverse LUT."""
    distorted_maximum_px: float = _distorted_maximum_radius_px(record)
    fx_px: float = float(record.intrinsic_matrix_row_major[0, 0])
    if selected_hypothesis == "documented":
        forward_lut_n: FloatArray = record.lens_lut
        corrected_to_distorted_lut_n: FloatArray = record.inverse_lut
        direction: DirectionName = "inverse_lut_corrected_to_distorted"
    elif selected_hypothesis == "swapped":
        forward_lut_n = record.inverse_lut
        corrected_to_distorted_lut_n = record.lens_lut
        direction = "lens_lut_corrected_to_distorted_swapped"
    else:
        forward_lut_n = record.lens_lut
        corrected_to_distorted_lut_n = record.inverse_lut
        direction = "numerically_inverted_forward_lut"
    forward_mapping: tuple[FloatArray, FloatArray] = _lut_mapping(distorted_maximum_px, forward_lut_n)
    forward_distorted_radius_px_n: FloatArray = forward_mapping[0]
    forward_corrected_radius_px_n: FloatArray = forward_mapping[1]
    corrected_maximum_index: int = int(np.argmax(forward_corrected_radius_px_n))
    corrected_maximum_px: float = float(forward_corrected_radius_px_n[corrected_maximum_index])
    if selected_hypothesis == "neither":
        monotonic_corrected_radius_px_n: FloatArray = forward_corrected_radius_px_n[
            : corrected_maximum_index + 1
        ]
        monotonic_distorted_radius_px_n: FloatArray = forward_distorted_radius_px_n[
            : corrected_maximum_index + 1
        ]
        if np.any(np.diff(monotonic_corrected_radius_px_n) <= 0.0):
            raise ValueError("forward LUT has no invertible monotonic branch")
        corrected_radius_px_n = np.linspace(
            0.0, corrected_maximum_px, forward_lut_n.size, dtype=np.float64
        )
        distorted_radius_px_n = np.interp(
            corrected_radius_px_n,
            monotonic_corrected_radius_px_n,
            monotonic_distorted_radius_px_n,
        )
    else:
        radial_mapping: tuple[FloatArray, FloatArray] = _lut_mapping(
            corrected_maximum_px, corrected_to_distorted_lut_n
        )
        corrected_radius_px_n = radial_mapping[0]
        distorted_radius_px_n = radial_mapping[1]
    model_names: tuple[str, ...] = (
        "Brown-Conrady k1..k3",
        "Brown-Conrady rational k1..k6",
        "Kannala-Brandt k1..k4",
    )
    fits: list[FitResult] = []
    for model_name in model_names:
        fits.append(
            _fit_one_model(
                corrected_radius_px_n,
                distorted_radius_px_n,
                fx_px,
                direction,
                model_name,
            )
        )
    return fits


def _float_array(payload: dict[str, Any], key: str) -> FloatArray:
    """Read one required JSON float array."""
    values: object = payload[key]
    if not isinstance(values, list):
        raise ValueError(f"{key} must be a JSON array")
    result_n: FloatArray = np.asarray(values, dtype=np.float64)
    if result_n.ndim != 1:
        raise ValueError(f"{key} must be one-dimensional")
    return result_n


def _record_from_payload(payload: dict[str, Any]) -> CalibrationRecord:
    """Validate and convert one CALPROBE JSON object."""
    intrinsic_flat_9: FloatArray = _float_array(payload, "intrinsicMatrix")
    if intrinsic_flat_9.size != 9:
        raise ValueError("intrinsicMatrix must contain 9 row-major floats")
    dimensions_2: FloatArray = _float_array(payload, "intrinsicMatrixReferenceDimensions")
    center_2: FloatArray = _float_array(payload, "lensDistortionCenter")
    if dimensions_2.size != 2 or center_2.size != 2:
        raise ValueError("reference dimensions and distortion center must contain 2 floats")
    lens_lut_n: FloatArray = _float_array(payload, "lensDistortionLookupTable")
    inverse_lut_n: FloatArray = _float_array(payload, "inverseLensDistortionLookupTable")
    if lens_lut_n.size < 2 or inverse_lut_n.size < 2:
        raise ValueError("both distortion LUTs must contain at least 2 floats")
    return CalibrationRecord(
        device_type=str(payload["device_type"]),
        gdc_enabled=bool(payload["gdc_enabled"]),
        gdc_supported=bool(payload["gdc_supported"]),
        intrinsic_matrix_row_major=intrinsic_flat_9.reshape((3, 3)),
        reference_width=float(dimensions_2[0]),
        reference_height=float(dimensions_2[1]),
        distortion_center_xy=center_2,
        lens_lut=lens_lut_n,
        inverse_lut=inverse_lut_n,
    )


def _read_log(log_path: Path) -> list[CalibrationRecord]:
    """Extract CALPROBE JSON objects from a mixed console log."""
    records: list[CalibrationRecord] = []
    for line_number, line in enumerate(log_path.read_text().splitlines(), start=1):
        marker_index: int = line.find("CALPROBE ")
        if marker_index < 0:
            continue
        json_text: str = line[marker_index + len("CALPROBE ") :].strip()
        if json_text == "DONE" or not json_text.startswith("{"):
            continue
        try:
            payload: object = json.loads(json_text)
            if not isinstance(payload, dict):
                raise ValueError("payload must be a JSON object")
            records.append(_record_from_payload(payload))
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise ValueError(f"invalid CALPROBE payload on line {line_number}: {error}") from error
    if not records:
        raise ValueError(f"no CALPROBE JSON objects found in {log_path}")
    return records


def _markdown_report(
    records: list[CalibrationRecord],
    fits_by_record: list[list[FitResult]],
    diagnostics: list[dict[str, Any]],
) -> str:
    """Render assumptions, inverse consistency, and fit metrics as Markdown."""
    lines: list[str] = [
        "# Lens distortion fits",
        "",
        "Apple `lensDistortionLookupTable` maps distorted (captured-image) radii to corrected radii.",
        "Its domain ends at the farthest reference-image corner. `inverseLensDistortionLookupTable` maps",
        "corrected radii to distorted radii, and its domain ends at the forward LUT's maximum corrected output.",
        "At each evenly spaced radius, `r_out = r_in * (1 + magnification)`. Fits model corrected→distorted",
        "radii normalized by `fx`; Kannala-Brandt uses `theta = atan(r_corrected / fx)`.",
        "If neither table pairing composes within 2 px, fitting numerically inverts the monotonic branch of",
        "the documented forward LUT and reports the composition decision as `neither`.",
        "",
        "## LUT composition check",
        "",
        "| device | GDC | hypothesis | decision | forward→inverse RMS px | forward→inverse max px | inverse→forward RMS px | inverse→forward max px |",
        "|---|---:|---|---|---:|---:|---:|---:|",
    ]
    for record, metric in zip(records, diagnostics, strict=True):
        for hypothesis in ("documented", "swapped"):
            hypothesis_metric: dict[str, float] = metric[hypothesis]
            lines.append(
                f"| {record.device_type} | {str(record.gdc_enabled).lower()} | {hypothesis} | "
                f"{metric['selected_hypothesis']} | "
                f"{hypothesis_metric['forward_then_inverse_rms_px']:.6f} | "
                f"{hypothesis_metric['forward_then_inverse_max_px']:.6f} | "
                f"{hypothesis_metric['inverse_then_forward_rms_px']:.6f} | "
                f"{hypothesis_metric['inverse_then_forward_max_px']:.6f} |"
            )
    lines.extend(
        [
            "",
            "## Model fits",
            "",
            "| device | GDC | corrected→distorted source | model | rms_px | max_px | pinhole error px | coefficients |",
            "|---|---:|---|---|---:|---:|---:|---|",
        ]
    )
    for record, fits in zip(records, fits_by_record, strict=True):
        for fit in fits:
            lines.append(
                f"| {record.device_type} | {str(record.gdc_enabled).lower()} | {fit.direction} | "
                f"{fit.model} | {fit.rms_px:.6f} | {fit.max_px:.6f} | {fit.pinhole_error_px:.6f} | "
                f"{', '.join(f'{name}={value:.10g}' for name, value in zip(fit.coefficient_names, fit.coefficients, strict=True))} |"
            )
    return "\n".join(lines) + "\n"


def _run_fitter(log_path: Path, output_directory: Path) -> None:
    """Fit every calibration in a console log and write Markdown plus JSON."""
    records: list[CalibrationRecord] = _read_log(log_path)
    diagnostics: list[dict[str, Any]] = [_round_trip_metrics(record) for record in records]
    fits_by_record: list[list[FitResult]] = [
        _fit_record(record, metric["selected_hypothesis"])
        for record, metric in zip(records, diagnostics, strict=True)
    ]
    markdown: str = _markdown_report(records, fits_by_record, diagnostics)
    output_directory.mkdir(parents=True, exist_ok=True)
    markdown_path: Path = output_directory / "lens_distortion_fits.md"
    json_path: Path = output_directory / "lens_distortion_fits.json"
    markdown_path.write_text(markdown)
    json_records: list[dict[str, Any]] = []
    for record, fits, metric in zip(records, fits_by_record, diagnostics, strict=True):
        json_records.append(
            {
                "device_type": record.device_type,
                "gdc_enabled": record.gdc_enabled,
                "gdc_supported": record.gdc_supported,
                "assumption": (
                    "lensDistortionLookupTable distorted_to_corrected with farthest-corner domain; "
                    "inverseLensDistortionLookupTable corrected_to_distorted with forward-output domain; "
                    "r_out=r_in*(1+magnification); radius_normalization=fx"
                ),
                "lut_composition": metric,
                "fits": [asdict(fit) for fit in fits],
            }
        )
    json_path.write_text(json.dumps({"calibrations": json_records}, indent=2) + "\n")
    print(markdown, end="")
    print(f"Wrote {markdown_path}")
    print(f"Wrote {json_path}")


def _run_self_test() -> None:
    """Verify corrected-to-distorted fitting and distinct paired-LUT domains."""
    known_coefficients_3: FloatArray = np.asarray([-0.08, 0.012, -0.0015], dtype=np.float64)
    fx_px: float = 1_900.0
    source_radius_px_n: FloatArray = np.linspace(0.0, 2_400.0, 129, dtype=np.float64)
    source_normalized_n: FloatArray = source_radius_px_n / fx_px
    target_radius_px_n: FloatArray = _brown3(source_normalized_n, known_coefficients_3) * fx_px
    result: FitResult = _fit_one_model(
        source_radius_px_n,
        target_radius_px_n,
        fx_px,
        "inverse_lut_corrected_to_distorted",
        "Brown-Conrady k1..k3",
    )
    recovered_coefficients_3: FloatArray = np.asarray(result.coefficients, dtype=np.float64)
    coefficient_error: float = float(np.max(np.abs(recovered_coefficients_3 - known_coefficients_3)))
    distorted_maximum_px: float = float(target_radius_px_n[-1])
    distorted_knots_px_n: FloatArray = np.linspace(
        0.0, distorted_maximum_px, source_radius_px_n.size, dtype=np.float64
    )
    corrected_knots_px_n: FloatArray = np.interp(
        distorted_knots_px_n, target_radius_px_n, source_radius_px_n
    )
    lens_lut_n: FloatArray = np.divide(
        corrected_knots_px_n,
        distorted_knots_px_n,
        out=np.ones_like(corrected_knots_px_n),
        where=distorted_knots_px_n != 0.0,
    ) - 1.0
    inverse_lut_n: FloatArray = np.divide(
        target_radius_px_n,
        source_radius_px_n,
        out=np.ones_like(target_radius_px_n),
        where=source_radius_px_n != 0.0,
    ) - 1.0
    composition: dict[str, float] = _composition_metrics(
        lens_lut_n, inverse_lut_n, distorted_maximum_px
    )
    composition_max_px: float = max(
        composition["forward_then_inverse_max_px"],
        composition["inverse_then_forward_max_px"],
    )
    if coefficient_error > 1e-8 or result.max_px > 1e-6 or composition_max_px > 0.1:
        raise AssertionError(
            "Brown recovery failed: "
            f"coefficient_error={coefficient_error:.3g}, max_px={result.max_px:.3g}, "
            f"composition_max_px={composition_max_px:.3g}"
        )
    print(
        "SELF-TEST PASS "
        f"coefficients={result.coefficients} coefficient_error={coefficient_error:.3g} "
        f"max_px={result.max_px:.3g} composition_max_px={composition_max_px:.3g}"
    )


def _parse_arguments() -> argparse.Namespace:
    """Parse the deliberately dependency-free command-line interface."""
    parser: argparse.ArgumentParser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", type=Path, help="Console log containing CALPROBE JSON lines")
    parser.add_argument("--out", type=Path, help="Directory for Markdown and JSON reports")
    parser.add_argument("--self-test", action="store_true", help="Run synthetic Brown recovery test")
    arguments: argparse.Namespace = parser.parse_args()
    if not arguments.self_test and (arguments.log is None or arguments.out is None):
        parser.error("--log and --out are required unless --self-test is used")
    return arguments


def main() -> None:
    """Run self-test or fit a CALPROBE console log."""
    arguments: argparse.Namespace = _parse_arguments()
    if arguments.self_test:
        _run_self_test()
        return
    _run_fitter(arguments.log, arguments.out)


if __name__ == "__main__":
    main()
