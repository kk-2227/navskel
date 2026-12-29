from navskel.catalog_ops import CatalogOperationError
from navskel.i18n import _, ngettext
from navskel.models import ValidationError


def missing_key_message(server_name: str) -> str:
    return _("Select a private SSH key for %(server)s before connecting.") % {"server": server_name}


def validation_error_message(error: BaseException) -> str:
    if not isinstance(error, ValidationError):
        return _("Invalid value")
    params = error.params
    if error.code == "nul_character":
        return _("This field contains a null character")
    if error.code == "required":
        return _("%(field)s: expected a non-empty string") % params
    if error.code == "option_injection":
        return _("%(field)s: value must not start with '-' (option injection)") % params
    if error.code == "whitespace":
        return _("%(field)s: whitespace is not allowed") % params
    if error.code == "port_type":
        return _("%(field)s: expected an integer") % params
    if error.code == "port_out_of_range":
        return _(
            "%(field)s: %(value)s is outside the range "
            "%(minimum)s–%(maximum)s") % params
    if error.code == "environment_too_long":
        return ngettext(
            "%(field)s: length %(length)s exceeds %(limit)s character",
            "%(field)s: length %(length)s exceeds %(limit)s characters",
            params["limit"],
        ) % params
    if error.code == "environment_control_characters":
        return _(
            "%(field)s: control characters (line breaks and tabs) are not "
            "allowed; the label must be single-line") % params
    if error.code == "route_self":
        return _("A server cannot be used as a hop for itself") % params
    if error.code == "route_missing_hop":
        return _("A hop server was not found in the catalog") % params
    if error.code == "route_duplicate_hop":
        return _("A hop is listed more than once in the route") % params
    if error.code == "route_cycle":
        return _("The route forms a cycle") % params
    if error.code == "route_nested":
        return _("A hop with its own route cannot be used as a hop in another route") % params
    if error.code == "route_too_many_hops":
        return _("A route cannot have more than %(limit)s hops") % params
    if error.code == "route_missing_owner":
        return _("The server for this route was not found") % params
    if error.code == "route_hops_type":
        return _("Route hops must be an ordered list of server IDs") % params
    if error.code == "route_plan_required":
        return _("This server uses a hop route; direct connection is not available") % params
    if error.code == "route_position_gap":
        return _("The hop order in the saved route is invalid") % params
    if error.code == "tunnel_wildcard_bind":
        return _("Bind address must be a specific IP address, not a wildcard or empty value") % params
    if error.code == "tunnel_bind_address":
        return _("Bind address must be an IPv4 or IPv6 address") % params
    if error.code == "tunnel_bind_family_mismatch":
        return _("Bind address version does not match the selected address family") % params
    if error.code == "tunnel_dynamic_destination":
        return _("Dynamic SOCKS rules must not have a fixed destination") % params
    if error.code == "tunnel_target_required":
        return _("Local and remote tunnel rules require a target host and port") % params
    if error.code == "tunnel_external_bind_consent":
        return _("An external bind address requires explicit local approval") % params
    if error.code == "tunnel_kind":
        return _("Tunnel rule kind is invalid") % params
    if error.code == "tunnel_family":
        return _("Tunnel address family is invalid") % params
    if error.code == "tunnel_rule_duplicate":
        return _("Rule identifiers in a tunnel profile must be unique") % params
    if error.code == "tunnel_rules_count":
        return _("A tunnel profile must contain between 1 and %(limit)s rules") % params
    if error.code == "tunnel_server_mismatch":
        return _("The tunnel profile belongs to a different server") % params
    if error.code == "tunnel_position_gap":
        return _("The rule order in the tunnel profile is invalid") % params
    if error.code == "tunnel_profile_limit":
        return _("A server can have at most %(limit)s tunnel profiles") % params
    return _("Invalid value")


def catalog_error_message(error: BaseException) -> str | None:
    if not isinstance(error, CatalogOperationError):
        return None
    if error.code == "server_name_taken":
        return _("A server with this name already exists")
    if error.code == "folder_name_taken":
        return _("A folder with this name already exists in this folder")
    return None
