# Hoja de ruta de hardboiled

Revisión del 26 de noviembre de 2026 sobre `4081523` (`1.1.0` más cambios sin publicar).

## Diagnóstico

Hardboiled ya cubre el ciclo de un trabajo práctico de sistemas embebidos. Compila C para RISC-V, depura con DWARF, simula MMIO e interrupciones y evalúa firmware por ciclos. La separación entre `Machine`, el runner y las interfaces permite que la TUI, el panel web y Cyberdeck compartan la misma máquina y su reloj. El proyecto cuenta con tutoriales, ejemplos de firmware y CI multiplataforma, con trabajos dedicados a Chromium y a la instalación como `uv tool`.

La prioridad es que el alumno pueda confiar en el binario que está ejecutando y recuperar una sesión después de un error. Después conviene afianzar las prácticas con periféricos interactivos y documentar los contratos que ya usa la cátedra. [Arquitectura](README.md#arquitectura) · [CI](.github/workflows/ci.yml) · [Cambios sin publicar](CHANGELOG.md#sin-publicar).

## P0 · Corregir el ciclo de edición y depuración

### 1. Invalidar la caché y recargar con las dependencias reales

**Implementado el 27 de noviembre de 2026.** La caché usa las dependencias de cada unidad y la versión del compilador. La TUI vigila el mismo manifiesto. Cada compilación se publica desde un directorio temporal exclusivo y la limpieza usa la fecha del último acceso al manifiesto. [Caché](src/hardboiled/buildcache.py) · [Recarga](src/hardboiled/watch.py) · [Compilación](src/hardboiled/toolchain.py).

- Las pruebas con Zig cubren la edición de un encabezado transitivo y la recarga en el runner, el sombreado de encabezados, la reutilización del ELF, la recuperación de un manifiesto faltante, la compilación concurrente y la limpieza por último uso. Se verificó el formato de dependencias con GCC del sistema. La ejecución completa con GCC para RISC-V queda para un entorno con esa toolchain. [Pruebas de compilación](tests/test_toolchain.py) · [Pruebas de recarga](tests/test_reload.py).

### 2. Recuperar sesiones con archivos de breakpoints dañados

**Confirmado.** `BreakpointStore.load()` lanza `AttributeError` si el archivo contiene `[]`. El lector da por hecho que la raíz es un objeto y la prueba existente cubre JSON con sintaxis inválida. La escritura actual modifica el archivo directamente. [Persistencia](src/hardboiled/core/session.py) · [Inicio del runner](src/hardboiled/core/runner.py) · [Pruebas de sesión](tests/test_session.py).

- Validar la estructura, la versión y los campos según el tipo de punto. Preservar la lectura de archivos válidos de versión 1 y emitir un aviso de sesión si se descartan datos.
- Escribir mediante un temporal en el mismo directorio y reemplazar el archivo al completar el guardado. Mantener la apertura de ejemplos en directorios de sólo lectura.
- **Cierre:** una sesión arranca con JSON truncado, una raíz de tipo incorrecto o una versión desconocida. Los puntos válidos de versión 1 conservan condiciones, conteo y rutas relativas, incluso al mover el proyecto.

## P1 · Preparar las prácticas y la próxima entrega

### 3. Probar la recuperación del panel web y de Cyberdeck

**Detectado por inspección.** Al resetear o recargar el firmware, el modelo de teclado se reinicia pero el puente conserva las teclas que recuerda por conexión. En Cyberdeck, cualquier sesión autenticada baja la IRQ al desconectarse, aunque otra sesión la esté usando. Las pruebas deben fijar qué comportamiento espera una práctica ante ambos casos. [Panel web](src/hardboiled/web.py) · [Modelo de periférico](src/hardboiled/hardware/external.py) · [Puente móvil](src/hardboiled/remote.py) · [Recarga del runner](src/hardboiled/core/runner.py).

- Definir qué pasa con una tecla sostenida en un reset o una recarga y sincronizar el estado del puente con el runner. Para Cyberdeck, decidir si la práctica admite un controlador activo o varios, y hacer que la liberación de la IRQ respete esa decisión.
- Verificar el flujo con navegador y firmware en CI. Probar también en una red de aula con un teléfono Cyberdeck y registrar las versiones probadas.
- **Cierre:** después de cerrar una pestaña, recargar con una tecla sostenida o perder Wi-Fi, las entradas vuelven al estado definido y una nueva interacción llega al firmware. La prueba de dos clientes verifica la política elegida.

### 4. Unificar la documentación de uso y validar la instalación de la entrega

**Detectado por inspección.** Hay dos copias casi idénticas del manual. La especificación web conserva el puerto `8767` en el diseño inicial y registra `8768` en el contrato implementado. La especificación de periféricos externos figura como implementada y muestra `size` y `channel`, mientras que la configuración usa `external_size` y el repositorio ofrece guiones y puentes específicos para web y móvil. [Manual principal](MANUAL.md) · [Copia en docs](docs/manual_de_uso.md) · [Especificación web](specs/02_aplicacion_web.md) · [Especificación de periféricos](specs/01_protocolo_perifericos_externos.md) · [Esquema de placa](src/hardboiled/config.py).

- Tomar `MANUAL.md` como referencia de uso, actualizar las guías con los contratos vigentes y marcar el transporte IPC genérico como propuesta. Conservar los enlaces existentes a ambas ubicaciones del manual.
- Declarar `websockets` como dependencia directa, dado que los dos puentes lo importan directamente y hoy llega a través de `cast-tools-common`. Ampliar el smoke test para instalar el artefacto fuera del repositorio y verificar que sirve el panel web con sus recursos empaquetados.
- **Cierre:** los ejemplos documentados validan su placa, compilan y se ejecutan en CI. El wheel de la entrega pasa el smoke test de instalación, proyecto nuevo y panel web. [Metadatos](pyproject.toml) · [Smoke test](scripts/smoke_install.py) · [Workflow de release](.github/workflows/release.yml).

## P2 · Proteger la equivalencia del emulador antes de ampliarlo

### 5. Extender las pruebas diferenciales de ejecución

El modo rápido ya se compara con el modo por instrucción para varios ELF, trampas y breakpoints. La suite diferencial es el punto de partida para cubrir los límites donde se cruzan los bloques de ejecución, los estímulos y las interrupciones. [CPU](src/hardboiled/core/cpu.py) · [Pruebas diferenciales](tests/test_fastmode.py) · [Guiones por ciclo](src/hardboiled/script.py).

- Añadir casos acotados con instrucciones comprimidas, entradas por guion cerca de un vencimiento del timer y despertar de `wfi`. Comparar salida UART, estado MMIO, motivo y dirección de parada, y los ciclos donde el contrato exige igualdad.
- Medir el rendimiento headless y la latencia de pausa sobre esos casos antes de extraer responsabilidades de `Cpu` o modificar sus hooks. Registrar versión de Unicorn y compilador para poder repetir la medición.
- **Cierre:** las comparaciones corren en CI y cualquier diferencia temporal se explica con un caso de prueba. Los cambios de rendimiento se pueden contrastar con una línea base reproducible.

## Secuencia propuesta

| Entrega | Dependencia | Esfuerzo orientativo |
| --- | --- | --- |
| Caché y recarga | Empezar con el caso confirmado, luego resolver compilación concurrente y limpieza | 2–4 días |
| Persistencia de sesión | Puede avanzar en paralelo con la caché | ½–1 día |
| Recuperación web y móvil | Acordar el comportamiento de entradas y disponer de un teléfono para la prueba de aula | 1–3 días |
| Documentación e instalación | Incorporar el comportamiento acordado y verificar el artefacto en CI | 1–2 días |
| Equivalencia del emulador | Completar antes de tocar los modos de ejecución | 2–4 días |

El siguiente pendiente es recuperar sesiones con archivos de breakpoints dañados. Los periféricos nuevos y el IPC genérico quedan en el backlog hasta que haya una práctica concreta que justifique su incorporación. [Backlog histórico](qol.md).

## Verificación de esta revisión

- `ruff check`, `ruff format --check` y `mypy` pasaron. En `pytest` pasaron 619 pruebas entre la corrida general y la repetición del caso del teclado matricial con la caché de la aplicación en un directorio escribible.
- Seis pruebas de integración web y móvil quedaron bloqueadas porque el entorno impide abrir sockets TCP locales. La construcción aislada del wheel quedó bloqueada al resolver `hatchling` por DNS. La prueba con Chromium quedó omitida por configuración.
