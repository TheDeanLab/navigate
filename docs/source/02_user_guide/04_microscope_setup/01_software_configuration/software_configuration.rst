.. _configuration_file:

======================
Advanced Configuration
======================

This page is the detailed reference for ``configuration.yaml`` and related
configuration files.

Before You Continue
-------------------

If you are still building your first working configuration, follow
:ref:`Configuring Navigate <configuring_navigate>` first. That page is optimized
for first-time setup.

Use this page when you need to:

* define multiple microscopes and inheritance,
* map hardware stage axes to logical axes,
* configure stage limits, offsets, and flip flags,
* tune zoom and waveform-related configuration files.

Configuration Files At A Glance
-------------------------------

* ``configuration.yaml``: hardware definitions, microscope definitions, limits,
  mappings, and core behavior.
* ``gui_configuration.yml``: GUI widget behavior defaults (for example, control
  step sizes and related widget behavior).
* ``multi_positions.yml``: saved multi-position table contents used by
  multi-position workflows.
* ``experiment.yml``: current runtime state (auto-updated by **navigate**).
* ``waveform_constants.yml``: saved waveform parameter values.
* ``waveform_templates.yml``: default waveform-repeat behavior.
* ``rest_api_config.yml``: REST API endpoint configuration for API-dependent
  plugins.

By default, **navigate** uses a local configuration directory:

* Windows: ``C:\Users\Username\AppData\Local\.navigate\config``
* macOS/Linux: ``~/.navigate/config``

.. tip::

   To open this directory from the GUI, use
   :menuselection:`File --> Open Configuration Files`.

Safe Editing Notes
------------------

The highest-impact fields for behavior and hardware safety are:

* ``axes_mapping``
* ``flip_<axis>`` entries
* stage limits (``*_min`` / ``*_max``)
* stage offsets (``*_offset``)

After editing these fields, validate motion carefully before acquisition.

For practical configuration examples, see
:ref:`Setting up an Axially Swept Light-Sheet Microscope <setup_aslm>` and
:ref:`Implementations <implemented_microscopes>`.

.. _multiple_microscopes:

Microscope Configurations
-------------------------

The ``configuration.yaml`` file contains one or more microscope definitions.
Each microscope is represented as a YAML dictionary.

Switching between microscopes in **navigate** allows you to move between
configurations or imaging modes that may use shared or unique hardware.

.. code-block:: yaml

   microscopes:
       microscope1:
           ...
       microscope2:
           ...

Here, ``microscope1`` and ``microscope2`` are microscope names that use
different hardware combinations. Microscope names should not contain spaces or
special characters such as ``<``, ``\``, ``#``, ``%``, or ``?``.

Microscope Inheritance
----------------------

When multiple microscopes share most hardware, the configuration file can
become repetitive. **navigate** supports inheritance to reduce duplication.
In the following example, ``microscope2`` inherits from ``microscope1`` and
overrides only the camera configuration.

.. code-block:: yaml

   microscopes:
       microscope1:
           camera:
               hardware:
                   type: HamamatsuOrca
                   ...
           ...
       microscope2(microscope1):
           camera:
               hardware:
                   type: HamamatsuFusion
                   ...
           ...

Microscope Hardware Specification
---------------------------------

Each microscope definition is expected to include ``daq``, ``camera``,
``remote_focus_device``, ``galvo``, ``filter_wheel``, ``stage``, ``zoom``,
``shutter``, ``mirror``, and ``lasers`` sections. Unused devices can be set to
synthetic implementations.

Most setup details are documented in :ref:`Supported Hardware <hardware_overview>`.
Additional explanations for commonly edited microscope sections are provided
below.

.. _configure_stages:

Stage Subsection
^^^^^^^^^^^^^^^^

The ``stage`` section of each microscope definition does three things:

1. Maps stage hardware from the ``hardware`` section into the microscope.
2. Defines software movement limits for each axis.
3. Optionally defines joystick-controlled axes.

.. code-block:: yaml

   microscopes:
       microscope1:
           stage:
               hardware:
                 -
                   name: stage
                   type: ASI
                   serial_number: 123456789
                   axes: [x, y, z, f] # Software axes
                   axes_mapping: [M, Y, X, Z] # Hardware API axis mapping

                 -
                   name: stage
                   type: SyntheticStage
                   serial_number: 987654321
                   axes: [theta]

           joystick_axes: [x, y, z]
           x_max: 100000
           x_min: -100000
           y_max: 100000
           y_min: -100000
           z_max: 100000
           z_min: -100000
           f_max: 100000
           f_min: -100000
           theta_max: 360
           theta_min: 0

           x_offset: 0
           y_offset: 0
           z_offset: 0
           theta_offset: 0
           f_offset: 0

           flip_x: False
           flip_y: False
           flip_z: False
           flip_f: False

First, define software axes for each stage device and map API axis names to
software axis names with ``axes_mapping``. In the example above, ASI ``M`` is
mapped to software ``X``.

For ``stages``, **navigate** expects the logical axes ``X``, ``Y``, ``Z``,
``F``, and ``Theta`` to be available for each microscope. If a physical axis is
not present, define it as a ``SyntheticStage`` (as shown for ``Theta``).

The ``joystick_axes`` entry defines which logical axes may be controlled by a
joystick.

Axis bounds (``*_min`` and ``*_max``) define the permitted destinations when
stage limits are enabled. Set them in :ref:`ui_advanced_stage_parameters`.
The experiment's ``StageParameters.limits`` flag controls enforcement across
all axes. Each microscope has its own travel limits.

The separate ``*_velocity_min`` and ``*_velocity_max`` settings restrict
which maximum speeds an operator can apply from :ref:`stage_velocity_settings`.
See :ref:`stage_motion_units` for the YAML keys and controller units.

Axis offsets (``*_offset``) are used to register microscopes relative to each
other. If ``microscope1`` is the reference microscope, an inherited microscope
can use offsets to move to the same sample location.

Finally, set flip flags (``flip_x``, ``flip_y``, ``flip_z``, ``flip_f``) to
match expected directionality. Correct flip configuration is required for
reliable :ref:`multi-position <ui_multiposition>` behavior.

.. _software_configuration_additional_axes:

Additional Non-Canonical Stage Axes
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

In addition to canonical logical axes ``X``, ``Y``, ``Z``, ``F``, and
``Theta``, you can define additional stage axes for specialized hardware.
Define these axes the same way as other stage entries, including appropriate
``*_min`` / ``*_max`` limits and ``*_offset`` values.

Additional axis identifiers must be unique within the microscope and must not
reuse canonical identifiers (``X``, ``Y``, ``Z``, ``F``, ``Theta``; similarly
``x``, ``y``, ``z``, ``f``, ``theta`` in YAML entries). Map custom hardware API
axes to these logical names through ``axes`` and ``axes_mapping``.

.. _software_configuration_stages:

Stage Axes Definition
^^^^^^^^^^^^^^^^^^^^^

Stage hardware coordinate systems often differ from optical coordinate
conventions. Use ``axes_mapping`` to map mechanical axes to **navigate** logical
axes.

By default, logical axes are interpreted as ``X``, ``Y``, ``Z``, ``Theta``
(rotation), and ``F`` (focus).

.. code-block:: yaml

   axes: [x, y, z, theta, f]
   axes_mapping: [x, y, z, r, f]

If a microscope's hardware ``Z`` axis corresponds to optical ``Y`` and hardware
``Y`` corresponds to optical ``Z``, map them as:

.. code-block:: yaml

   axes: [x, y, z, theta, f]
   axes_mapping: [x, z, y, r, f]

.. _stage_editor_range:

Editing Range for Long-Travel Stages
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The :guilabel:`Stage Limits` tab accepts linear coordinates from
−1,000,000 to +1,000,000 µm by default. These bounds apply to the editor
across microscopes. Changing them leaves the actual travel limits unchanged.
The editor also accommodates existing coordinates outside that range.

To change the editing range, open :menuselection:`Window --> Graphical User
Interface Settings`, find :guilabel:`Stage Limits` and edit :guilabel:`min`
and :guilabel:`max`. Select :guilabel:`Apply` and reopen the stage popup.
You can also set these values at the top level of :file:`gui_configuration.yml`
while **navigate** is closed. Older configurations receive these defaults
when loaded.

.. code-block:: yaml

   stage_limits:
     min: -1000000
     max: 1000000

For example, a controller that reports −250 mm on its Y motor displays
−250,000 µm in the F row when ``axes: [z, f]`` maps to
``axes_mapping: [X, Y]``. In this case use ``f_min`` and ``f_max`` for travel
and ``f_velocity_min`` and ``f_velocity_max`` for speed. Use the velocity
units displayed in the F row.

Joystick Axes Definition
^^^^^^^^^^^^^^^^^^^^^^^^

If you use a joystick, GUI controls can be disabled for joystick-controlled
axes. Define joystick axes in the stage section:

.. code-block:: yaml

   joystick_axes: [x, y, z]

.. note::

   Joystick axes should be defined in logical (optical) coordinates.
   For the axis-mapping example above, if joystick motion controls optical
   ``Y`` (hardware ``Z``), set:

.. code-block:: yaml

   joystick_axes: [y]

.. _idle_stage_position_refresh:

Automatic Idle Position Refresh
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

While **navigate** is idle, supported stages refresh their displayed coordinates
approximately once per second. This lets you see joystick movement without
pressing :guilabel:`Stop Stages`. Automatic refresh reads coordinates without
stopping or moving the stage. It pauses during all acquisitions, including
continuous acquisition, and during software-controlled stage operations.

This release supports synthetic stages and ASI stages whose shared controller
has a known axis order and read/write timeouts greater than zero and no longer
than one second. Other stages retain their existing manual refresh behavior.
Slow responses reduce the refresh rate; communication failures trigger longer
retry intervals. An in-progress serial query must finish or time out before
another command can use that connection.

Before enabling polling on physical hardware, verify joystick readbacks and
Stop Stages response timing. On an ASI MS2000, also verify repeated readbacks
interleaved with normal movement commands: the bounded polling transaction
reads its complete reply directly, without the normal command path's buffer
cleanup or 0.1-second post-write delay. Emulated-device tests do not establish
that this timing is suitable for a particular controller or firmware.

The small indicator at the right of the :guilabel:`Stage Positions` heading
briefly lights after each successful refresh and is dark otherwise. Hover over
it for details about paused, stale, partial, or unavailable readbacks. Failed
reads leave the last displayed coordinates in place. A coordinate being edited
or waiting for a move is not replaced by an automatic readback.

Refresh is enabled by default for supported devices. Open
:guilabel:`Advanced Parameters` below :guilabel:`Z-Stack Start/Stop` on the
:guilabel:`Stage Control` tab, select a microscope, and change
:guilabel:`Stage Polling Enabled` beside :guilabel:`Stage Limits Enabled`.
The change applies immediately; use :guilabel:`Save` to retain it across launches.
The checkbox is unchecked and read-only when the selected microscope has no
supported stages. In a mixed configuration, only supported stages are polled.

The preference is stored as ``position_polling`` directly under the microscope's
``stage`` section in :file:`configuration.yaml`, alongside ``hardware`` and
``joystick_axes``. If editing that file manually, restart **navigate** afterward.

Zoom Subsection
^^^^^^^^^^^^^^^

The ``zoom`` section configures zoom devices (or other magnification-changing
hardware). For example, a Dynamixel actuator can control an Olympus MVXPLAPO
zoom wheel.

.. code-block:: yaml

   microscopes:
       microscope1:
           zoom:
               hardware:
                   name: zoom
                   type: DynamixelZoom
                   servo_id: 1
               position:
                   0.63x: 0
                   1x: 627
                   2x: 1711
                   3x: 2301
                   4x: 2710
                   5x: 3079
                   6x: 3383
               pixel_size:
                   0.63x: 9.7
                   1x: 6.38
                   2x: 3.14
                   3x: 2.12
                   4x: 1.609
                   5x: 1.255
                   6x: 1.044
               stage_positions:
                   BABB:
                       f:
                           0.63x: 0
                           1x: 1
                           2x: 2
                           3x: 3
                           4x: 4
                           5x: 5
                           6x: 6

Here, ``position`` defines actuator position values per zoom level.
``pixel_size`` defines effective pixel size at each zoom setting.
``stage_positions`` can compensate focus shifts between zoom values for specific
immersion media (for example, ``BABB``).

Even if your microscope has no zoom actuator, include a ``zoom`` section that
defines effective pixel size:

.. code-block:: yaml

   zoom:
     hardware:
       name: zoom
       type: SyntheticZoom
       servo_id: 1
     position:
       N/A: 0
     pixel_size:
       N/A: 0.168

.. _experiment_file:

Experiment File
---------------

The ``experiment.yml`` file stores the current software state, including laser
parameters, camera parameters, save options, and z-stack settings. Users
normally do not need to edit this file manually. **navigate** updates it
automatically during use and on exit.

.. _configure_waveforms_constants:

Waveform Constants File
-----------------------

The ``waveform_constants.yml`` file stores waveform parameters exposed through
:menuselection:`Microscope Configuration --> Waveform Parameters`.
Users normally do not need to edit this file manually. **navigate** updates it
automatically during use and on exit.

:guilabel:`Camera Delay` is the delay between the acquisition trigger and the
camera trigger, in milliseconds. The value in ``waveform_constants.yml`` is
used during acquisition and is shared by all microscope modes in the active
configuration. Loading another waveform constants file updates the value used
by the data acquisition device.

For compatibility with older configurations, **navigate** initializes a missing
or non-numeric ``camera_delay`` from the first configured microscope's legacy
``camera.delay`` value, or its older ``camera.delay_percent`` value. If neither
value exists, the default is 1 millisecond. After migration, set Camera Delay
through the Waveform Parameters popup rather than adding it to a camera block.

.. _configure_waveform_templates:

Waveform Templates File
-----------------------

The ``waveform_templates.yml`` file stores default repeat behavior for specific
waveforms. Edit this file only when adding new waveform behaviors.

REST API Configuration File
---------------------------

The ``rest_api_config.yml`` file defines REST API endpoints used for get/post
operations. This is only needed when using plugins that depend on the REST API,
such as ilastik integration. For setup details, see
:ref:`case_study_ilastik`.

Post-Edit Validation Checklist
------------------------------

After manual configuration edits:

1. Launch in synthetic mode first (``navigate -sh``) to confirm the file loads.
2. Launch with hardware and verify stage-direction behavior on each axis.
3. Confirm limits and offsets by testing short, safe moves near expected bounds.
4. Verify camera orientation and flip behavior against stage movement.
5. Confirm multi-position moves go in the expected direction before running long acquisitions.
