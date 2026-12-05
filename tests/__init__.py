"""Test package for OrderCart.

The ``tests`` directory is a regular package so that ``import tests.test_x``
keeps working even when a third-party dependency installs its own top-level
``tests`` package into site-packages (neonize's ``linkpreview`` dependency
ships one, and a regular package there would otherwise shadow this namespace
folder).
"""
