# Comprar datos de Synthora desde un cliente MCP

El adaptador se ejecuta en el equipo del comprador y usa las API HTTP publicadas por Synthora. Incluye la búsqueda gratuita `synthora_search` y 33 servicios con precios de 0,001 a 0,05 USDC por llamada. El catálogo corresponde al 25 de diciembre de 2026. Cada compra requiere comprobar la oferta vigente. La disponibilidad de datos y la liquidación dependen del servicio elegido.

## Inicio sin pagos

Usa Python 3.10 o posterior. El paquete no requiere instalar bibliotecas. Desde la carpeta donde guardaste `synthora-x402.pyz`, comprueba el catálogo sin conectarte a la red.

```bash
python3 -I synthora-x402.pyz --check
```

El resultado debe indicar 33 productos, 34 herramientas y `signed_relay: false`. Si trabajas con el código fuente, sustituye el archivo `.pyz` por `synthora_stdio.py` y mantén junto a él `synthora_catalog.json` y `x402_bridge.py`.

Añade una entrada de transporte stdio a tu cliente MCP. Sustituye la ruta por la ubicación absoluta del archivo revisado.

```json
{
  "mcpServers": {
    "synthora": {
      "command": "python3",
      "args": ["-I", "/ruta/verificada/synthora-x402.pyz"]
    }
  }
}
```

Pide a `synthora_search` una búsqueda con `{"query":"defi yields","max_price_usdc":0.01}`. La búsqueda es local. Deberías obtener `defi_yields` por 0,01 USDC, con argumento de ejemplo `{}`. Al invocar el producto se envían los argumentos a su API HTTPS para consultar el precio. En el modo inicial se devuelve `quotes_only` y la consulta termina sin firma ni cargo.

## Compras con autorización del comprador

Utiliza un cliente que implemente [x402 para MCP](https://github.com/x402-foundation/x402/blob/main/specs/transports-v2/mcp.md), con autorización y límites de gasto configurados en tu cartera. Una herramienta MCP genérica puede consultar precios sin disponer de la capacidad de firmar. **Nunca introduzcas claves, semillas ni firmas en los argumentos de las herramientas.**

Para habilitar compras, añade `"--allow-signed"` al final de `args` y reinicia el cliente. Por ejemplo, `["-I", "/ruta/verificada/synthora-x402.pyz", "--allow-signed"]`. Este permiso acepta solicitudes ya firmadas. Algunos clientes x402 firman automáticamente. Configura tus límites o confirmación previa antes de activarlo. El tope de cada producto se aplica por solicitud. El presupuesto total se gestiona en el cliente comprador.

1. El primer `tools/call` consulta la API sin pago. La respuesta `isError: true` contiene la oferta x402 v2 en `structuredContent` y en `content[0].text` con el mismo JSON.
2. El cliente comprador aprueba y firma una autorización EIP-3009. En la misma sesión, envía la misma herramienta y los mismos argumentos con el sobre en `params._meta["x402/payment"]`.
3. El adaptador coteja el importe exacto, el destino, el activo, el receptor, la vigencia y la oferta. Antes del único envío firmado vuelve a consultar la API sin pago. Un cambio de contrato o una discrepancia bloquea el envío.
4. Si el servicio comunica una liquidación correcta y entrega el resultado, el adaptador devuelve los datos completos en `content[0].text` y el recibo del servidor en `_meta["x402/payment-response"]`. La verificación de la firma y la liquidación corresponden al servicio y su facilitador. El adaptador no consulta la cadena por su cuenta.

**Si hay una interrupción**, revisa el recibo y la actividad de la cartera antes de volver a pagar. `settlement_unconfirmed` indica que se intentó transmitir la autorización y se desconoce el resultado. `delivery_unconfirmed` indica que se recibió un comprobante del vendedor y faltó una entrega válida. No repitas el cobro. La marca `paymentMade` de un cliente, por sí sola, no confirma que se liquidara el pago. La protección local frente a repeticiones se limita a la sesión y al periodo de validez. El adaptador no conserva firmas en disco.

## Límites de la integración

- Solo se aceptan los destinos HTTPS revisados, sin redirecciones, y los importes exactos fijados en `synthora_catalog.json`. La red es Base (`eip155:8453`), el activo USDC (`0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913`) y el receptor `0x6D9F318463168fF637b50E5b9a21392e97c7c167`.
- El transporte admite x402 v2 `exact` con autorización EIP-3009 de 65 bytes de firma y plazo de 300 segundos. No admite Permit2, cuentas que requieran otros formatos de firma ni pruebas gratuitas que dependan de la cabecera `X-WALLET`.
- El adaptador envía los argumentos de cada producto para consultar el precio y para la compra autorizada. Revisa antes qué información compartes con el proveedor. No hay telemetría ni almacenamiento persistente.
- Para `dnsdomain` y `defi_llama_tvl_ranking` se serializan los argumentos como texto JSON en el campo HTTP `input`. El ejemplo de `exchange_rates_verified` usa datos sintéticos que debes sustituir por los tuyos. El filtrado de etiquetas de [Bazaar](https://github.com/x402-foundation/x402/blob/main/specs/extensions/bazaar.md) no altera precios, destinatarios ni activos.
- La lista es local y está fijada por una suma de comprobación. Para cambiar el catálogo hay que revisar precios, contratos y esquemas y actualizar la suma en el código. Este programa no sustituye al servidor MCP remoto.

## Verificación local del código

Desde la carpeta del adaptador, con un archivo de salida nuevo, ejecuta las pruebas y genera el paquete autocontenido.

```bash
python3 -I tests/test_x402_bridge.py -v
python3 -I scripts/build_stdio.py synthora-x402.pyz
python3 -I synthora-x402.pyz --check
```

El empaquetador verifica el resultado e imprime su SHA-256. Las pruebas usan datos simulados sin fondos. Para contrastar además el SDK oficial con un conjunto local de capturas, instala las dependencias de desarrollo en una carpeta separada.

```bash
npm install --prefix .sdk-test --ignore-scripts --no-fund --no-audit --save-exact \
  @x402/mcp@2.35.0 @x402/core@2.35.0 @x402/evm@2.35.0 @modelcontextprotocol/sdk@1.32.0
node tests/replay_x402.mjs /ruta/a/capturas .sdk-test
```

Esta última comprobación opcional necesita los archivos locales `mcp-list.body`, `mcp-quote.body`, `mcp-quotes/*.json` y `respuestas/*.json`. Para probar el paquete construido, añade `synthora-x402.pyz` como último argumento del comando de Node. El proceso de prueba desactiva los sockets en Python y simula tanto la firma como la entrega. No demuestra una venta, una liquidación real ni la recepción de fondos.
