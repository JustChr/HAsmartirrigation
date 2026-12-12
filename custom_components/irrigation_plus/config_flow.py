"""Config flow for the Irrigation Plus integration."""

import voluptuous as vol
from homeassistant import config_entries, exceptions
from homeassistant.core import callback
from homeassistant.helpers.selector import selector

from . import const
from .helpers import CannotConnect, InvalidAuth, validate_api_key
from .migrate_domain import (
    async_legacy_config_seed,
    async_legacy_install_present,
    async_legacy_weather_profile,
    plan_credential_warning,
)
from .options_flow import SmartIrrigationOptionsFlowHandler


class SmartIrrigationConfigFlow(config_entries.ConfigFlow, domain=const.DOMAIN):
    """Config flow for SmartIrrigation."""

    def __init__(self) -> None:
        """Initialize the SmartIrrigationConfigFlow instance."""
        self._errors = {}
        self._name = ""
        self._use_weather_service = False
        self._weather_service_api_key = ""
        self._weather_service = ""
        self._migrate_offered = False
        self._migrate_seed: dict | None = None
        self._migrate_warning: str | None = None
        # not needed anymore because versions are hardcoded
        # self._forecasting_api_version = 3.0

    async def async_step_user(self, user_input=None):
        """Handle a flow initialized by the user."""

        self._errors = {}
        # Only a single instance of the integration
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")

        # Offer to import a pre-#120 "Smart Irrigation" install before asking
        # the user to configure anything from scratch (#120). Only on the first
        # pass: once they have answered the migrate step it must not reappear.
        if user_input is None and not self._migrate_offered:
            self._migrate_offered = True
            if await async_legacy_install_present(self.hass):
                return await self.async_step_migrate()

        if user_input is not None:
            try:
                await self._check_unique(user_input[const.CONF_INSTANCE_NAME])
                self._name = user_input[const.CONF_INSTANCE_NAME]
                self._use_weather_service = user_input[const.CONF_USE_WEATHER_SERVICE]
                if not self._use_weather_service:
                    # else create the entry right away
                    return self.async_create_entry(title=const.NAME, data=user_input)
                return await self._show_step_1(user_input)
            except NotUnique:
                self._errors["base"] = "name"
        return await self._show_step_user(user_input)

    async def async_step_migrate(self, user_input=None):
        """Offer to carry a pre-#120 Smart Irrigation install over (#120).

        Seeds the weather settings and the API key into the new entry's data AT
        CREATION. Merging them afterwards with ``async_update_entry`` triggers a
        reload that drops them — altmenorg hit exactly that doing this rename,
        and said so on #120.
        """
        if user_input is not None:
            if not user_input.get(const.CONF_MIGRATED_FROM_LEGACY, True):
                # Declined: fall through to a normal, empty set-up. The old
                # storage file stays on disk, untouched and unused.
                return await self._show_step_user(None)

            seed = await async_legacy_config_seed(self.hass)

            # Decide the warning BEFORE the defaults below. `setdefault` writes
            # use_weather_service=False into an empty seed, which is the right
            # thing to CREATE the entry with -- weather cannot run without its
            # key -- but read back as "they had no weather service" it silences
            # the warning for exactly the installs that lost one.
            #
            # The store, consulted second and never for credentials (it has
            # never held any -- #128), answers which service that was. The key
            # lived in the old config entry and nowhere else, so an install
            # that removed Smart Irrigation before adding us arrives with
            # everything else imported perfectly and no credential, which is
            # what makes it so easy to miss. Left unsaid, the first evidence is
            # weather quietly not updating days later.
            profile = await async_legacy_weather_profile(self.hass)
            warn_about = plan_credential_warning(seed, profile)

            seed[const.CONF_MIGRATED_FROM_LEGACY] = True
            seed.setdefault(const.CONF_INSTANCE_NAME, const.NAME)
            seed.setdefault(const.CONF_USE_WEATHER_SERVICE, False)
            await self._check_unique(seed[const.CONF_INSTANCE_NAME])

            self._migrate_seed = seed
            if warn_about:
                self._migrate_warning = warn_about
                return await self.async_step_credentials()
            return self.async_create_entry(title=const.NAME, data=seed)

        return self.async_show_form(
            step_id="migrate",
            data_schema=vol.Schema(
                {
                    vol.Required(const.CONF_MIGRATED_FROM_LEGACY, default=True): bool,
                }
            ),
            errors=self._errors,
        )

    async def async_step_credentials(self, user_input=None):
        """Tell the user the API key could not be carried across.

        Informational only -- the entry is created either way. Asking for the
        key here would mean validating it mid-migration and failing the import
        over a typo; Setup -> Weather service already does that job properly,
        and everything else has imported by this point.
        """
        seed = self._migrate_seed or {}
        if user_input is not None:
            return self.async_create_entry(title=const.NAME, data=seed)

        return self.async_show_form(
            step_id="credentials",
            data_schema=vol.Schema({}),
            description_placeholders={
                "service": self._migrate_warning or "",
            },
            errors=self._errors,
        )

    async def _show_step_user(self, user_input):
        return self.async_show_form(
            step_id="user",
            description_placeholders={"docs": const.DOCUMENTATION_URL},
            data_schema=vol.Schema(
                {
                    vol.Required(const.CONF_INSTANCE_NAME, default=const.NAME): str,
                    vol.Required(const.CONF_USE_WEATHER_SERVICE, default=True): bool,
                }
            ),
            errors=self._errors,
        )

    async def async_step_step1(self, user_input=None):
        """Handle a step 1."""

        self._errors = {}
        if user_input is not None:
            try:
                self._weather_service = user_input[const.CONF_WEATHER_SERVICE].strip()
                raw_key = user_input.get(const.CONF_WEATHER_SERVICE_API_KEY) or ""
                self._weather_service_api_key = raw_key.strip()
                user_input[const.CONF_USE_WEATHER_SERVICE] = self._use_weather_service
                user_input[const.CONF_INSTANCE_NAME] = self._name
                user_input[const.CONF_WEATHER_SERVICE_API_KEY] = (
                    self._weather_service_api_key
                )
                await validate_api_key(
                    self.hass, self._weather_service, self._weather_service_api_key
                )
                return self.async_create_entry(title=const.NAME, data=user_input)

            except InvalidAuth:
                self._errors["base"] = "auth"
            except CannotConnect:
                self._errors["base"] = "auth"

            return await self._show_step_1(user_input)
        return await self._show_step_1(user_input)

    async def _show_step_1(self, user_input):
        return self.async_show_form(
            step_id="step1",
            description_placeholders={"docs": const.DOCUMENTATION_URL},
            data_schema=vol.Schema(
                {
                    vol.Required(const.CONF_WEATHER_SERVICE): selector(
                        {"select": {"options": const.CONF_WEATHER_SERVICES}}
                    ),
                    vol.Optional(const.CONF_WEATHER_SERVICE_API_KEY, default=""): str,
                }
            ),
            errors=self._errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Get options flow."""
        return SmartIrrigationOptionsFlowHandler(config_entry)

    async def _check_unique(self, thename):
        """Test if the specified name is not already claimed."""
        await self.async_set_unique_id(thename)
        self._abort_if_unique_id_configured()


class NotUnique(exceptions.HomeAssistantError):
    """Error to indicate there is invalid auth."""
