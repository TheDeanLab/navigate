================
Popups And Tools
================

This page documents popup windows and utility dialogs used across **navigate**.

.. _ui_file_save_dialog:

File Saving Dialog (Misc. Notes Tab)
====================================

.. image:: ../../images/popup_save_dialog_misc_notes.png
   :align: center
   :alt: File Saving Dialog popup showing the Misc. Notes tab.

This dialog appears when acquisition starts in a save-enabled mode (non-continuous) with :ref:`Save Data <ui_timepoint_settings>` enabled. You can provide text in the :guilabel:`Misc. Notes` field to be saved alongside acquisition metadata.

.. _ui_file_save_dialog_bdv:

File Saving Dialog (BDV Settings Tab)
=====================================

.. image:: ../../images/popup_save_dialog_bdv_settings.png
   :align: center
   :alt: File Saving Dialog popup showing the BDV Settings tab.

Use this tab to configure BDV-related shear, rotation, and downsampling metadata. This information will be saved in the BDV XML file alongside acquired data when :ref:`Save Data <ui_timepoint_settings>` is enabled, enabling the correct spatial interpretation of your data in BDV and compatible tools. More about BDV can be found on the ImageJ website: https://imagej.net/plugins/bdv/.

.. _ui_autofocus:

Autofocus Settings
==================

.. image:: ../../images/popup_autofocus_settings.png
   :align: center
   :alt: Autofocus Settings popup.

This popup configures autofocus behavior used by :ref:`features <user_guide_features>`.
You can open it from :ref:`Quick Launch Buttons <ui_quick_launch_buttons>` or
from the :menuselection:`Autofocus` menu.

By default, autofocus runs in two passes: one coarse and one fine. The coarse
pass uses larger step sizes to locate the best focus region, and the fine pass
searches locally around that coarse peak. If the peak lies outside the defined
search range, the routine currently does not expand the range automatically.
The routine can run on different focusing axes when compatible stage hardware
is available.

To run autofocus, press :guilabel:`Start Autofocus`. The focus metric is the
Shannon entropy of the discrete cosine transform, which is used to find the
region of highest contrast (best focus). Spline-fit and test-significance
buttons are already present in preparation for additional intelligent autofocus
functionality in future updates.

While an acquisition is active, press :guilabel:`Stop Acquisition` to cancel
autofocus or the acquisition in which it is running. This uses **navigate**'s
standard acquisition shutdown to stop acquisition threads and hardware before
returning the controls to their idle state.

:guilabel:`Start Autofocus` is disabled while an autofocus routine is starting
or running and is restored when autofocus completes. During a Continuous Scan,
it remains available between autofocus routines so autofocus can be injected
without stopping the live acquisition.

The :guilabel:`Channel` must be active in Channel Settings. Choose a
:guilabel:`Calibration` action before pressing :guilabel:`Start Autofocus`:

* :guilabel:`Regular` focuses the selected channel without calculating a channel
  offset.
* :guilabel:`Capture Reference` focuses the selected channel, makes it the
  zero-defocus calibration channel, and retains its best-focus position for the
  current calibration sequence.
* :guilabel:`Populate Defocus` focuses the selected channel and writes the
  difference from the previously captured reference into that channel's
  :guilabel:`Defocus` value. Capture a reference first.
* :guilabel:`Auto Defocus` uses the selected channel as the reference, focuses
  every other active channel, and populates all active channel offsets in one
  sequence. Stop any acquisition before starting it.

The popup's :guilabel:`Reference` status reports the calibration reference.
:guilabel:`Populate Defocus` requires the captured focus retained by the current
popup session. The resulting per-channel :guilabel:`Defocus` values are stored
with the experiment settings and are used during acquisition.

.. _ui_waveform_parameters:

Waveform Parameters
===================

.. image:: ../../images/popup_waveform_parameters.png
   :align: center
   :alt: Waveform Parameter Settings popup.

Use this popup to configure waveform amplitudes, offsets, timing, and smoothing
used by :ref:`Waveform Settings <ui_waveform_settings>`. The
:guilabel:`Camera Delay` value is measured in milliseconds and is saved in
``waveform_constants.yml``. It is shared by all microscope modes in the active
configuration.

Advanced Galvo Setting
======================

.. image:: ../../images/popup_advanced_waveform_channel_1.png
   :align: center
   :alt: Advanced Galvo Setting popup showing the Channel 1 tab.

This advanced popup is opened from Waveform Parameters and provides channel-specific galvo amplitude and offset settings. When more than one channel is configured, each channel's settings are shown on a separate tab.

.. _ui_configure_microscopes:

Configure Microscopes
=====================

.. image:: ../../images/popup_configure_microscopes.png
   :align: center
   :alt: Configure Microscopes popup.

Open this popup from :menuselection:`Microscope Configuration --> Configure Microscope`
in :ref:`ui_microscope_configuration`.
This window selects the primary microscope and helps inspect multi-microscope
hardware assignments.

Optical Magnification Calibration
=================================

Open :menuselection:`Camera --> Optical Magnification Calibration`
to measure micrometers per unbinned pixel for the current microscope and zoom.
Choose an in-plane stage axis, scan a textured specimen, review the displacement
fit and residuals, then accept or reject the result. Acceptance saves to the
active configuration file and updates the current field of view.
See :ref:`optical_pixel_size_calibration` for the procedure and accuracy checks.

.. _ui_advanced_stage_parameters:

Advanced Stage Parameters
=========================

Open :menuselection:`Stage Control --> Advanced Stage Parameters` or select
:guilabel:`Advanced Parameters` on the :ref:`stage_control_notebook` tab.
Choose a :guilabel:`Microscope` at the top of the window. Each row uses
the :ref:`logical axis name <software_configuration_stages>` for that
microscope. For example, a physical Y motor mapped to focus appears as F.

Set travel limits and home positions
------------------------------------

.. image:: ../../images/popup_advanced_stage_parameters.png
   :align: center
   :alt: Stage Limits tab with minimum, maximum, home, offset and direction controls by axis.

1. Select :guilabel:`Stage Limits`. Enter the minimum and maximum coordinates
   for each axis in micrometers, or degrees for Theta. Use the controller's
   coordinate system. A long-travel stage can have most of its travel on
   one side of zero. The fields support stages with 400 mm of travel.
2. To copy the current position into a minimum, maximum or home field,
   select :guilabel:`Update` beside that field. This reads the position
   without moving the stage. The field expands to accommodate a larger
   reading. Leave :guilabel:`Home Position` blank if you do not need a
   software destination.
   Select :guilabel:`Revert limits` to discard pending minimum, maximum and
   home edits without moving the stage.
3. Keep :guilabel:`Stage Limits Enabled` selected to enforce travel limits
   across the experiment. Select :guilabel:`Save` to store the selected
   microscope's bounds in :file:`configuration.yaml`. Closing the window
   or selecting another microscope also saves the Stage Limits settings.
   Each save checks the minimum, maximum and home together before applying them.

Leave clearance from physical switches and any obstacles. After changing
limits or the controller origin, check the current position, saved stack
endpoints and multiposition coordinates before starting an acquisition.

Use :guilabel:`Stage Offsets` to align positions between microscopes and
:guilabel:`Reverse Direction` to change a movement control's direction.
See :ref:`coordinate_system`, :ref:`idle_stage_position_refresh` and
:ref:`stage_editor_range` for setup details.

.. _stage_velocity_settings:

Set velocity and acceleration
-----------------------------

.. image:: ../../images/popup_stage_velocity.png
   :align: center
   :alt: Stage Velocity tab with allowed ranges, live velocity and acceleration, Save Limits and Apply.

1. Stop acquisition and wait for the stage to stop. Select :guilabel:`Stage Velocity`
   to read the controller. Record the current values if you plan to restore them.
   Unavailable settings are disabled. In Virtual Devices mode the values are
   simulated.
2. To limit the speeds you can apply, enter the minimum on the left and the
   maximum on the right under :guilabel:`Allowed Velocity Range`. Use the units
   shown beside :guilabel:`Maximum Velocity`. Leave a bound blank to remove it.
   Select :guilabel:`Save Limits` to save all edited ranges for this microscope
   before applying a change on an edited row.
   This leaves the controller settings unchanged, even when the current speed
   falls outside the new range.
3. Check :guilabel:`Notes` and the units beside each field. Enter a positive
   maximum velocity, acceleration, or both for one axis. Use values appropriate
   for the mounted load. For ASI, enter a whole number of milliseconds for
   the ramp. A longer ramp gives a gentler start at the same maximum speed.
4. Select :guilabel:`Apply` in that row. **navigate** checks the speed against
   the available bounds, then reads back both supported settings. It reports
   any mismatch, including a change to a setting you left alone. A controller
   may round to a speed or ramp time it can represent.
5. If a write fails, check the returned values. One change may already
   have taken effect. :guilabel:`Refresh` reloads the current settings and
   discards unsaved ranges and unapplied edits on all rows. To restore a
   previous setting, enter the recorded value, apply it and check the readback.

If :guilabel:`Notes` shows **Live speed outside limits**, choose a speed
within the displayed range and apply it before moving. If a setting is
unavailable, check the controller connection and support for that axis, then
select :guilabel:`Refresh`. A shared speed can have just one editable row.

Applying settings does not move the stage. Changes affect subsequent moves on
the same physical controller, including moves from other microscopes sharing
it. Some controllers retain settings after power cycling. Device startup
settings can also override them. Closing the popup, switching microscopes and
saving limits never apply these edits.

See :ref:`stage_motion_units` for controller-specific units and restrictions.

Servo profiles
--------------

For connected Zaber stages that support servo presets, an additional
:guilabel:`Servo Profiles` tab shows LIVE tuning, stored startup tuning and
comparison with an approved profile. Backup, approval and preset actions are
explicit. The ordinary :guilabel:`Save` button and closing the popup never
write hardware tuning. See :ref:`zaber_servo_profiles` for commissioning,
hardware referencing and recovery.

.. _ui_multiposition_tiling_wizard:

Tiling Wizard
=============

.. image:: ../../images/popup_tiling_wizard.png
   :align: center
   :alt: Multi-Position Tiling Wizard popup.

The tiling wizard calculates tiled position grids from start/end coordinates, field-of-view size, and overlap.
Open it from :ref:`ui_multiposition_buttons` in :ref:`ui_multiposition`.

1. Set axis start and end positions.
2. Confirm FOV distance and overlap.
3. Click :guilabel:`Populate Multi-Position Table`.


Advanced Camera Settings
========================

.. image:: ../../images/popup_advanced_camera_settings.png
   :align: center
   :alt: Advanced Camera Settings popup.

Use this popup for microscope selection, image-direction settings and camera controls.

:guilabel:`Camera bit depth` shows the connected driver's confirmed setting.
Stop acquisition before changing it. Choose an available depth and wait for the
camera to confirm it. The confirmed choice belongs to that microscope's experiment
settings and is included when you save the experiment. A failed change restores
the confirmed value; if restoration fails, reconnect the camera before acquiring.

A disabled control includes an explanation: the driver may not support changes,
the current mode may have fixed depth, or acquisition may be running. Unknown
depth is shown as :guilabel:`Unknown`, without assuming it is 16-bit. Choices are
discovered from the camera; an untested model is not enabled by its product name.

8-bit images use one byte per pixel in memory and supported image files. 12-bit
and 16-bit images both use two bytes per pixel; packed 12-bit file storage is not
included. Counts are preserved without display rescaling in the saved data.
Reduced depth may increase camera throughput, depending on its mode and connection;
software selection alone does not guarantee a higher frame rate. Confirm that the
lower dynamic range is suitable for your experiment. ORCA-Lightning remains
read-only until its coupled HDR/full-well settings are supported.

Hamamatsu timing outputs
-------------------------

.. figure:: ../../images/popup_hamamatsu_outputs.png
   :align: center
   :alt: Advanced camera popup with three timing-output tabs and programmable pulse controls.

   Example editor using simulated capabilities. Available fields depend on the camera.

For supported Hamamatsu cameras, :guilabel:`Hamamatsu Timing Outputs` provides a
tab for each physical output reported by the driver. ORCA-Quest 2 has three:
:guilabel:`TIMING 1`, :guilabel:`TIMING 2`, and :guilabel:`TIMING 3`.

1. Stop acquisition and select the microscope. If necessary, click
   :guilabel:`Apply sensor mode` before configuring its outputs.
2. Choose each output's function. :guilabel:`Programmable pulse` provides a
   reference signal, delay and pulse duration, with timing entered in seconds.
   :guilabel:`Trigger ready` follows camera readiness; it has no programmable
   pulse duration. Exposure signals and constant Low/High are offered only when
   the driver reports support.
3. Choose polarity and any additional supported options. The displayed ranges
   and increments come from the connected camera. Some drivers unlock timing
   controls only after applying :guilabel:`Programmable pulse` once.
4. Click :guilabel:`Apply Outputs` to apply all connector selections together.
   Wait for readback confirmation. Editing a field alone does not change hardware.
5. Click :guilabel:`Save` to retain the confirmed settings as camera defaults.
   Closing the popup also applies pending edits and saves defaults; an error
   keeps the popup open.

:guilabel:`Readout start (Vsync)` is a readout reference, not an exposure-start
signal. Line timing (Hsync), its pre-pulse count, and shared synchronization options
appear only when reported by the driver. Global exposure is unavailable in
Light-Sheet mode. Timing values are validated; unsupported or out-of-range
requests produce an error rather than being silently clamped.

Successful application updates the experiment portion of the shared settings.
It does **not** immediately write an experiment file. Acquisition saves these
settings with the dataset, and the existing application-close path saves
:file:`~/.navigate/config/experiment.yml`. :guilabel:`Save` writes defaults to
the active :file:`configuration.yaml`. On restart, explicit experiment values
take precedence; missing values are filled from these camera defaults. This
also retains bit depth, scan speed, correction choices, trigger source and cooling.
Before acquisition reapplies the saved outputs, the editor displays the saved
selections and reports when they differ from the camera. :guilabel:`Apply Outputs`
restores them immediately while stopped.

Output configuration controls electrical timing, not laser power. Check the
camera output voltage and drive capability against the receiving device's input
and termination requirements. A laser controller may need a buffer or waveform
generator between it and the camera. Changing output functions can change the
electrical level even with acquisition stopped; switching is not guaranteed to
be free of transient pulses.

For a Vortran Stradus in digital modulation mode, use the laser head's rear SMB
digital-modulation input. See :ref:`vortran_digital_modulation_wiring` for the
distinction from the control box's front analog input and a reported bench check.

Camera Map Settings
===================

.. image:: ../../images/popup_camera_map_settings.png
   :align: center
   :alt: Camera Map Settings popup.

This popup supports loading dark-frame stacks and generating camera offset/variance maps. More information can be found in the :ref:`SNR Visualization Mode <snr_mode>` section of the developer deep dive.

.. _ui_performance_diagnostics:

Performance Diagnostics
=======================

.. image:: ../../images/popup_performance_diagnostics.png
   :align: center
   :alt: Performance Diagnostics popup window.

Open from :menuselection:`File --> Performance Diagnostics` to inspect acquisition, display, and histogram timing behavior.

Adaptive Optics
===============

.. image:: ../../images/popup_adaptive_optics_tony_wilson.png
   :align: center
   :alt: Adaptive Optics popup showing the Tony Wilson tab.

This tab contains iterative optimization controls and mode selection for adaptive optics routines.

Adaptive Optics (CNN-AO Tab)
============================

.. image:: ../../images/popup_adaptive_optics_cnn_ao.png
   :align: center
   :alt: Adaptive Optics popup showing the CNN-AO tab.

The CNN-AO tab provides model-based adaptive optics controls within the same popup.

Feature List Popup
==================

.. image:: ../../images/popup_feature_list.png
   :align: center
   :alt: Feature List popup for creating or editing feature lists.

Use this popup to create feature lists, preview graph layout, and edit serialized feature content.

Feature Config Popup
====================

.. image:: ../../images/popup_feature_config.png
   :align: center
   :alt: Feature Configuration popup for editing feature node parameters.

This popup configures the selected feature node and its arguments.

Feature Advanced Settings Popup
===============================

.. image:: ../../images/popup_feature_advanced_settings.png
   :align: center
   :alt: Feature Advanced Settings popup.

Use this popup to define and save advanced parameter mappings for feature arguments.

Ilastik Settings
================

.. image:: ../../images/popup_ilastik_settings.png
   :align: center
   :alt: Ilastik Settings popup.

This popup configures ilastik project integration, target labels, and segmentation usage options.

Plugins Popup
=============

.. image:: ../../images/popup_plugins.png
   :align: center
   :alt: Plugins popup used for plugin uninstall management.

This popup lists installed plugins and supports uninstall operations.
