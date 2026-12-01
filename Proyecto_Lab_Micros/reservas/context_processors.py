def carrito_global(request):
    """Expone el carrito y su total de elementos en todas las plantillas."""
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        return {
            "carrito_solicitud": {},
            "carrito_total_items": 0,
        }

    session = getattr(request, "session", {})
    carrito = session.get("carrito_solicitud") or session.get("carrito") or {}

    if isinstance(carrito, dict):
        total_items = 0
        for item in carrito.values():
            if isinstance(item, dict):
                try:
                    total_items += int(item.get("cantidad", 1) or 1)
                except (TypeError, ValueError):
                    total_items += 1
            else:
                try:
                    total_items += int(item or 1)
                except (TypeError, ValueError):
                    total_items += 1
    elif isinstance(carrito, list):
        total_items = len(carrito)
    else:
        total_items = 0

    return {
        "carrito_solicitud": carrito,
        "carrito_total_items": total_items,
    }

