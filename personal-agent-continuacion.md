# Estado actual y guía para continuar

Este documento resume la arquitectura implementada. Para la instalación y los
comandos operativos, consulta el [README](README.md), el
[contrato de API](docs/API_CONTRACT.md) y el
[estado de refactorización](docs/refactoring-review.md).

## Arquitectura actual

- `app.py` sirve el router compatible con OpenAI en el puerto 8101. Dirige las
  peticiones a conversación general, Home Assistant o Training Coach y puede
  usar memoria persistente en Supabase.
- `training-coach-agent/` contiene la API y las herramientas especializadas
  para entrenamiento.
- `training-coach-bridge/` expone el Training Coach como API compatible con
  OpenAI para Open WebUI.
- `mcp_bridge.py` sirve el endpoint MCP en el puerto 8102. Publica directamente
  las herramientas de Training Coach, gestión de planes y NTC; no delega las
  llamadas al router LLM de `app.py`.
- ChatGPT y Claude pueden conectarse al endpoint remoto
  `https://webui.err-hass.duckdns.org/mcp` mediante OAuth. El modelo del cliente
  decide cuándo invocar una herramienta y el bridge local ejecuta esa
  herramienta.
- `stack.sh` administra y comprueba los servicios locales descritos en el
  README. Open WebUI se ejecuta por separado.

## Configuración MCP

Configura `MCP_BRIDGE_TOKEN` en `.env` para clientes locales y para el chequeo
del stack. Configura `MCP_OAUTH_USERNAME` y un `MCP_OAUTH_PASSWORD` distinto
para autorizar clientes remotos. Si no se define la contraseña OAuth, se usa
el token del bridge como alternativa.

El endpoint remoto requiere HTTPS. El proxy NGINX debe enviar `/mcp` y las
rutas OAuth/discovery a `personal-agent-mcp-bridge` en el puerto 8102, según
[`deploy/openwebui.conf`](deploy/openwebui.conf). Las herramientas disponibles
y sus argumentos se mantienen en el
[contrato MCP](docs/API_CONTRACT.md#mcp-bridge).

## Validación

Usa `./stack.sh check` para verificar el estado de los servicios, las rutas
HTTP y el descubrimiento de herramientas MCP. Esta comprobación no envía
prompts a un modelo. Los tests del bridge y de OAuth están en
`tests/test_mcp_bridge.py` y `tests/test_mcp_oauth.py`.
