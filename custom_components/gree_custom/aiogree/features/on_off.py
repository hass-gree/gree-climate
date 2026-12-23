"""Plain on/off features: one column, no rules."""

from ..api import GreeProp, OperationMode
from .base import OnOffFeature


class Light(OnOffFeature):
    """The display and the indicators of the unit."""

    default_column = GreeProp.FEAT_LIGHT


class LightSensor(OnOffFeature):
    """The light sensor that turns the display on and off, while the display is on."""

    default_column = GreeProp.FEAT_SENSOR_LIGHT
    needs = (Light,)


class FreshAir(OnOffFeature):
    """The fresh air valve, on units that have one."""

    default_column = GreeProp.FEAT_FRESH_AIR


class XFan(OnOffFeature):
    """X-Fan: the fan keeps running for a while after the unit is turned off."""

    default_column = GreeProp.FEAT_XFAN
    modes = (OperationMode.cool, OperationMode.dry)


class Health(OnOffFeature):
    """Health (cold plasma), on units with an anion generator."""

    default_column = GreeProp.FEAT_HEALTH


class UvLamp(OnOffFeature):
    """The UV lamp, on units that have one. Separate from Health."""

    default_column = GreeProp.FEAT_UV_LAMP


class AntiDirectBlow(OnOffFeature):
    """Keeps the air from blowing straight at people."""

    default_column = GreeProp.FEAT_ANTI_DIRECT_BLOW
