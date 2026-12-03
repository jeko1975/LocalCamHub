# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Numeric policy shared by private driver and all child-process runners."""
import math
def finite_number(value,name,*,positive=False,maximum=None):
    if type(value) not in (int,float):raise ValueError(name+' must be a finite number.')
    try:valid=math.isfinite(value)
    except (OverflowError,TypeError,ValueError):valid=False
    if not valid or positive and value<=0 or maximum is not None and value>maximum:
        raise ValueError(name+' must be a finite number within policy.')
    return value
