.. _optical_pixel_size_calibration:

Calibrating Optical Pixel Size
==============================

Use :menuselection:`Camera --> Optical Magnification Calibration`
to measure the specimen distance represented by one camera pixel. **navigate**
moves a stage through known distances, aligns images of the same specimen, and
fits image displacement against stage readback. The result is micrometers per
unbinned pixel for the current microscope and zoom.

Prepare the specimen
--------------------

Choose a fixed, dense specimen with irregular texture. Focus carefully, use an
unsaturated exposure, and keep the illumination and focus unchanged during the
scan. Select one imaging channel in Channel Settings, then stop acquisition.

Choose a waveform template that triggers one frame at a time, such as
:guilabel:`Default`. In Light-Sheet mode, select a unidirectional readout.
Calibration checks for repeated triggers before camera setup or stage motion.
Use :guilabel:`Frames per position` to average multiple exposures.

The chosen stage axis must translate the specimen **within the focal plane**.
Camera rotation within that plane is allowed. An oblique stage axis or a move
through a three-dimensional specimen changes the structures being imaged and
can bias the measurement even if a fit looks straight. This method assumes the
stage's distance calibration is accurate and that unbinned pixels have the
same optical scale in both image directions.

Checking binning on an ORCA-Quest 2
-----------------------------------

Use :guilabel:`Normal` sensor mode to compare 1×1 and 2×2 binning.
The Quest 2 Light-Sheet mode requires 1×1. With a full 4096 × 2304 sensor
region, the 2×2 image is 2048 × 1152. Keep the same specimen region, axis
and scan distance for both measurements. The popup converts the measured
shifts to unbinned pixels, so the reported pixel sizes should agree within
measurement uncertainty. You do not need to double the saved scale.

Measure
-------

1. Select the microscope, zoom and desired camera ROI and binning before opening
   the popup. Its header identifies the current pixel size and configuration file.
2. Choose the :guilabel:`In-plane axis` and :guilabel:`Selected channel`.
   The popup remembers settings for each microscope and zoom on normal exit.
   Check the restored axis and start coordinate before running a scan.
3. Enter an absolute :guilabel:`Start coordinate (µm)`, or press
   :guilabel:`Use current position` after choosing the axis. Other stage axes
   stay at their current specimen coordinates; normal channel preparation can
   apply that channel's configured focus offset.
4. Enter a positive :guilabel:`Step size (µm)` and a
   :guilabel:`Signed distance (µm)`. A negative distance scans in the negative
   direction. Choose 4 to 100 steps. The exact endpoint is included, so the final
   step can be shorter. Total travel must be at most 35% of the smaller field
   of view, estimated from the existing pixel size.
5. Set :guilabel:`Settling time (s)` long enough for motion and vibration to
   stop. :guilabel:`Frames per position` averages 1 to 10 raw frames before
   registration; the default is three. Longer averaging increases light dose.
6. Enable :guilabel:`Measure reverse pass` to check directional agreement.
   If needed, enter a :guilabel:`Backlash approach (µm)`. The stage approaches
   each pass from that distance beyond its first position. All scan and
   approach targets are checked against enabled stage limits before acquisition.
7. Press :guilabel:`Run calibration`. The popup reports progress while the main
   image display shows acquired frames. The acquisition progress bars count all
   planned frames, including averaging and the reverse pass.
   :guilabel:`Cancel scan` stops acquisition
   without accepting a result or returning the scanned axis. Normal acquisition
   cleanup can still restore the channel's focus offset.

:guilabel:`Return to original position on success` returns the scanned axis to
its coordinate before the scan, after all measurements finish. Other axes are
not restored. Rejected image quality does not prevent this planned return when
the scan itself completes.

Review and accept
-----------------

The left plot shows image displacement in unbinned pixels against stage
displacement in micrometers, with a fitted line for each direction. The right
plot shows residuals: differences between the measurements and the fitted line.
A good scan has small, unstructured residuals and closely agreeing forward and
reverse results. The fit uses both image displacement components, so an in-plane
camera rotation does not change the estimated pixel size.

The algorithm registers each position to the first image with subpixel
cross-correlation. It does not accumulate frame-to-frame displacements. It checks
image texture, usable overlap, correlation strength, repeated correlation peaks,
and saturation when the camera's output bit depth is known. A robust fit excludes
outlying positions. Acceptance requires at least five reliable positions per
pass, at least 20 unbinned pixels of measured travel, and reliable positions
spanning at least 50% of each pass's measured scan range. The fraction of excluded
positions is reported for review rather than used as a fixed rejection cutoff.
Fits must have R² of at least 0.995 and RMS residuals no larger than
1% of the measured travel or 0.5 pixels, whichever is larger. Forward and reverse
pixel sizes must agree within 2% and their image motion directions within two
degrees. A reversal offset greater than 1% of travel or one unbinned pixel
(whichever is larger) is a warning when these slope checks pass; inspect backlash
or drift before accepting.

Press :guilabel:`Accept and save` to replace the current microscope/zoom's
``zoom.pixel_size`` entry in the configuration file shown in the header.
**navigate** appends the scan settings, camera and channel settings, initial
stage coordinates, binning, timestamp, fit diagnostics and individual measurements
to :file:`pixel_size_calibration.yml` beside :file:`configuration.yaml`.
For a custom filename such as :file:`scope.yaml`, the history file is
:file:`scope.yaml.pixel_size_calibration.yml`. The next accepted measurement
moves records previously embedded in that microscope's zoom settings into the
history file. The microscope configuration remains the source of the active scale.

Missing pixel-size entries that were
defaulted at startup can be calibrated and saved. Existing comments and
unrelated configuration text are preserved. After the write
succeeds, the new value is immediately used by the running software and its
field-of-view calculations. Other zoom entries are preserved. This calibration
applies to all channels at that microscope/zoom; it is not channel-specific.
If microscopes share inherited zoom settings, the save creates independent zoom
entries where needed so other microscopes keep their existing calibration after
restart as well as during the current session.

:guilabel:`Reject`, cancellation, and a failed save leave the current pixel size
unchanged. A failed quality check disables acceptance and explains why the scan
should be repeated. Raw calibration frames are not saved by this workflow.

Improve accuracy
----------------

* Measure several specimen regions and compare repeated runs. A straight fit
  alone cannot reveal an incorrectly calibrated stage or an out-of-plane axis.
* Repeat with a second known in-plane axis when possible. Disagreement can reveal
  optical anisotropy, distortion, alignment problems or stage calibration errors.
* Use the same immersion medium, optical path and zoom used for experiments.
  Repeat calibration after changing these conditions.
* Increase settling time or use a backlash approach if reversal offsets persist.
  Keep the reverse pass enabled when checking mechanical repeatability.
* For an independent absolute accuracy check, compare with a calibrated specimen
  graticule. Fit residuals describe repeatability, not traceable absolute accuracy.

Synthetic devices can exercise the workflow but do not validate physical stage
accuracy or optical scale. Their default random images are not a translating
specimen and are expected to fail correlation checks.


Reviewing and exporting diagnostics
-----------------------------------

The displacement and residual panels show retained measurements and fitted outliers.
The sampling-coverage panel shows every position, including failed registrations
that have no measurable displacement. Crosses mark exclusions; the scrollable
list gives each excluded position and its reason. All panels cover the full
measured scan range. Residuals describe retained-fit precision, not stage accuracy.
Use the plot toolbar's save button to export PDF or SVG for vector graphics.
Warnings remain visible before acceptance and are saved with the measurement.
