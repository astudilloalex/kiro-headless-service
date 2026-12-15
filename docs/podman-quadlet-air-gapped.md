# Instalar Kiro Headless Service con Podman Quadlet en un servidor air-gapped

Esta guía despliega la API y el worker como servicios **rootless** de systemd. Si ya tienes un servidor PostgreSQL, empieza por la [instalación con PostgreSQL externo](podman-quadlet-postgresql-externo.md). La variante local incluye PostgreSQL 19 en Podman. Ambas preparan el paquete en una máquina conectada, cargan las imágenes desde disco en destino y admiten la caché de Kiro CLI en modo `offline`. Los comandos usan Bash.

| Entorno | Modo | Prueba de aceptación |
|---|---|---|
| Servidor totalmente aislado de Internet | `KHS_ENGINE=simulated`, acceso a la base local o por LAN, sin clave de Kiro | Crear trabajos, esperar a que terminen y leer sus resultados desde la API |
| Instalación offline con salida autorizada al proveedor | `KHS_ENGINE=kiro`, caché precargada y salida del worker hacia Kiro | Obtener una respuesta real de `/v1/chat/completions` |

Kiro ejecuta la inferencia en su servicio remoto. La caché contiene el cliente de línea de comandos. La instalación con PostgreSQL local publica la API en `127.0.0.1:8000` y mantiene PostgreSQL dentro del puente privado. [Requisitos de red de Kiro](https://kiro.dev/docs/privacy-and-security/firewalls/) · [Unidades Quadlet del repositorio](../deploy/quadlet/)

## 1. Comprobar los dos equipos

Usa dos equipos Linux de la misma arquitectura, `x86_64` o `aarch64`. En el equipo conectado necesitas el checkout de la revisión que vas a desplegar, Git y Podman. En destino necesitas systemd como gestor de usuario, Podman con Quadlet (esta guía se verificó con 5.4.2), cgroups v2, Netavark con Aardvark DNS, soporte de red rootless, `newuidmap` y `newgidmap`. Ten disponibles Bash, GNU tar, coreutils, OpenSSL, curl y Python 3. Reserva espacio para el paquete, su extracción, las imágenes cargadas, la caché ejecutable y el crecimiento de PostgreSQL.

Si aún faltan paquetes del sistema, instálalos desde el repositorio firmado de la distribución en la red aislada o mediante un medio offline. En Debian 13, con ese repositorio ya configurado, un administrador puede ejecutar el siguiente comando.

```bash
sudo apt-get install podman uidmap passt netavark aardvark-dns iproute2 curl openssl python3
```

En destino, inicia una **sesión de la cuenta Linux que será dueña del servicio**. Usa esa cuenta para importar, arrancar, consultar y respaldar el despliegue. El almacenamiento de Podman y las unidades de usuario pertenecen a esa cuenta.

```bash
uname -m
podman --version
podman info --format 'rootless={{.Host.Security.Rootless}} cgroups={{.Host.CgroupsVersion}} red={{.Host.NetworkBackend}}'
podman unshare cat /proc/self/uid_map /proc/self/gid_map
systemctl --user list-units --type=target
loginctl show-user "$(id -un)" -p Linger
ss -ltn '( sport = :8000 )'
```

Espera `rootless=true cgroups=v2 red=netavark`, rangos subordinados suficientes para mapear el UID/GID 10001 y un puerto libre. Si faltan rangos, el administrador debe asignarlos sin solapamientos en `/etc/subuid` y `/etc/subgid`. Para que el servicio arranque al encender el equipo y sobreviva al cierre de sesión, habilita *linger* una vez para esta cuenta. [Manual de Quadlet](https://docs.podman.io/en/v5.4.2/markdown/podman-systemd.unit.5.html) · [Manual de loginctl](https://www.freedesktop.org/software/systemd/man/latest/loginctl.html)

```bash
sudo loginctl enable-linger "$(id -un)"
loginctl show-user "$(id -un)" -p Linger
```

## 2. Preparar el paquete en la máquina conectada

Ejecuta estos bloques desde la raíz de un checkout limpio de la revisión elegida y en la misma sesión. La imagen del servicio se construye desde ese código. Si tu CI ya publicó la imagen `runtime` de esa revisión, puedes sustituir el `podman build` por un `podman pull` de su digest aprobado seguido de `podman tag` al nombre de `$app`. La versión del servicio y la versión de Kiro CLI tienen numeración independiente. [Publicación de imágenes](publishing.md) · [Manifiesto de la CLI](../src/kiro_headless_service/kiro-release.json)

```bash
set -euo pipefail
umask 077
modo_pg=${KHS_POSTGRES_MODE:-local}
[[ $modo_pg == local || $modo_pg == external ]] || { echo 'KHS_POSTGRES_MODE debe ser local o external' >&2; exit 1; }
rev=$(git rev-parse HEAD)
app="localhost/khs-release:git-$rev"
pg=docker.io/library/postgres:19.0-bookworm@sha256:f8b826440669ad283328d2ac8326682539eddd91867904ad5abf4ec19269d241
pg_local=localhost/khs-postgres:19.0-bookworm
stage=$(mktemp -d)
out="$HOME/khs-paquetes/$rev-$(uname -m)-$modo_pg"
mkdir -p "$out" "$stage/runtime-cache"

podman build --target runtime -t "$app" .
podman save --format oci-archive -o "$stage/service.oci.tar" "$app"
podman image inspect --format '{{.Id}}' "$app" > "$stage/service.id"
if [[ $modo_pg == local ]]; then
  podman pull "$pg"
  podman tag "$pg" "$pg_local"
  podman save --format oci-archive -o "$stage/postgres.oci.tar" "$pg_local"
  podman image inspect --format '{{.Id}}' "$pg_local" > "$stage/postgres.id"
fi
```

Descarga el runtime fijado por la imagen. Si ya tienes el archivo oficial para esta arquitectura, define `KHS_CLI_ARCHIVE` con su ruta absoluta antes de este bloque. Esa variante ejecuta incluso la preparación con la red desactivada. Ambas rutas verifican el archivo según el manifiesto, la versión del ejecutable y la interfaz V3. No requieren cuenta de Kiro.

Si el despliegue será exclusivamente simulado y prefieres omitir la CLI, conserva vacío `$stage/runtime-cache`, salta el bloque de preparación siguiente y omite el comando `runtime-info` del paso 3. Para activar después la inferencia real necesitarás importar la caché correspondiente a la imagen.

```bash
prep=(--rm --pull=never --userns=keep-id:uid=10001,gid=10001
      -v "$stage/runtime-cache:/var/lib/kiro:z")
if [[ -n ${KHS_CLI_ARCHIVE:-} ]]; then
  podman run "${prep[@]}" --network=none \
    -v "$KHS_CLI_ARCHIVE:/transfer/kiro.tar.gz:ro,z" \
    "$app" prepare-runtime --archive /transfer/kiro.tar.gz
else
  podman run "${prep[@]}" "$app" prepare-runtime
fi
```

Empaqueta las imágenes, la caché, las unidades, la configuración de ejemplo y la prueba que podrá ejecutar el operador. La lista explícita deja las credenciales de la máquina de preparación fuera del paquete.

```bash
if [[ $modo_pg == external ]]; then
  cp -R deploy/quadlet-external "$stage/quadlet"
  cp deploy/quadlet/khs-app-{api,worker,migrate}.container "$stage/quadlet/"
  cp deploy/quadlet/khs-app-.container.d/10-common.conf "$stage/quadlet/khs-app-.container.d/"
else
  cp -R deploy/quadlet "$stage/quadlet"
fi
cp -R --parents examples/service.json examples/kiro scripts/container_smoke.py \
  src/kiro_headless_service/kiro-release.json docs/podman-quadlet-{air-gapped,postgresql-externo}.md "$stage/"
printf '%s\n' "$modo_pg" > "$stage/POSTGRES_MODE"
printf '%s\n' "$rev" > "$stage/REVISION"
uname -m > "$stage/ARCH"
tar -C "$stage" -cf "$out/khs.tar" .
(cd "$out" && sha256sum khs.tar > khs.tar.sha256)
du -h "$out/khs.tar"
```

Transfiere `khs.tar` y `khs.tar.sha256` al directorio `~/khs-entrada` del usuario de servicio. Confirma el SHA-256 esperado por un canal de confianza independiente. Conserva el paquete identificado por revisión y arquitectura para reinstalar o volver a esa versión. [Exportación de imágenes](https://docs.podman.io/en/v5.4.2/markdown/podman-save.1.html) · [Importación de imágenes](https://docs.podman.io/en/v5.4.2/markdown/podman-load.1.html)

## 3. Importar en el servidor aislado

Ejecuta los bloques siguientes en la misma sesión de la cuenta de servicio. Ante un fallo del checksum o de arquitectura, detén la instalación antes de cargar imágenes.

```bash
set -euo pipefail
umask 077
cd "$HOME/khs-entrada"
sha256sum -c khs.tar.sha256
base="$HOME/.local/share/kiro-headless"
cfg="$HOME/.config/kiro-headless"
units="${XDG_CONFIG_HOME:-$HOME/.config}/containers/systemd/kiro-headless"
install -d -m 700 "$base/releases" "$base/runtime-cache"
bundle=$(mktemp -d "$base/releases/import-XXXXXXXX")
tar --no-same-owner -xf khs.tar -C "$bundle"
test "$(cat "$bundle/ARCH")" = "$(uname -m)"
cat "$bundle/REVISION"
modo_pg=local
if [[ -f "$bundle/POSTGRES_MODE" ]]; then read -r modo_pg < "$bundle/POSTGRES_MODE"; fi
[[ $modo_pg == local || $modo_pg == external ]] || { echo 'Modo PostgreSQL desconocido' >&2; exit 1; }
printf 'PostgreSQL: %s\n' "$modo_pg"

podman load -i "$bundle/service.oci.tar"
podman tag "$(cat "$bundle/service.id")" localhost/khs-service:offline
if [[ $modo_pg == local ]]; then
  podman load -i "$bundle/postgres.oci.tar"
  pg_local=$(sed -n 's/^Image=//p' "$bundle/quadlet/khs-db.container")
  test "$(podman image inspect --format '{{.Id}}' "$pg_local")" = "$(cat "$bundle/postgres.id")"
fi
cp -a "$bundle/runtime-cache/." "$base/runtime-cache/"
podman run --rm --pull=never --network=none --userns=keep-id:uid=10001,gid=10001 \
  -e KHS_CLI_BOOTSTRAP=offline -v "$base/runtime-cache:/var/lib/kiro:ro,z" \
  localhost/khs-service:offline runtime-info
```

Para esta revisión, espera `cli_version: 3.10.3`, `agent_engine: v3` y `verified: version_and_v3_help_no_inference`. Este paso ejecuta la CLI con la caché de destino, incluso si después eliges el motor simulado. Conserva la ruta de `$bundle` para repetir las pruebas.

**Si el paquete indica `external`, continúa en [Conectar la aplicación al servidor PostgreSQL existente](podman-quadlet-postgresql-externo.md#2-configurar-la-conexión-en-el-servidor-de-la-aplicación).** Los pasos 4 a 8 de esta página administran la variante con base local.

## 4. Crear las credenciales y la configuración inicial

Ejecuta este bloque **solo en la primera instalación**. `mkdir` detiene el bloque si el directorio de configuración ya existe. Conserva las credenciales en actualizaciones y respaldos privados. PostgreSQL usa una contraseña propia. Los clientes HTTP usan otro token. El worker simulado arranca con `worker.env` vacío.

```bash
test "$modo_pg" = local
mkdir -p "$HOME/.config"
mkdir -m 700 "$cfg"
cp "$bundle/examples/service.json" "$cfg/service.json"
cp -R "$bundle/examples/kiro" "$cfg/kiro"
db_password=$(openssl rand -hex 32)
api_token=$(openssl rand -hex 32)
printf 'POSTGRES_DB=kiro\nPOSTGRES_USER=kiro\nPOSTGRES_PASSWORD=%s\n' \
  "$db_password" > "$cfg/postgres.env"
{
  printf 'KHS_DATABASE_URL=postgresql+psycopg://kiro:%s@postgres:5432/kiro\n' "$db_password"
  printf 'SERVICE_API_TOKEN=%s\n' "$api_token"
  printf '%s\n' 'KHS_ENGINE=simulated' 'KHS_CLI_BOOTSTRAP=offline'
} > "$cfg/app.env"
: > "$cfg/worker.env"
chmod 600 "$cfg/"*.env
unset db_password api_token
```

`service.json` autoriza al consumidor de ejemplo, sus perfiles y sus agentes. Los archivos nativos están en `$cfg/kiro`. Los contenedores de la aplicación mapean el usuario del host al UID/GID 10001 y montan la configuración como `:ro,z` para compartirla bajo SELinux. La caché necesita un sistema de archivos que permita ejecutar binarios. [Referencia de configuración](configuration.md)

## 5. Instalar las unidades y arrancar

```bash
install -d -m 700 "$units"
cp -R "$bundle/quadlet/." "$units/"
```

Si 8000 ya está ocupado, selecciona un puerto libre antes del arranque. Por ejemplo, para usar 8002, ejecuta `sed -i 's/127.0.0.1:8000:8000/127.0.0.1:8002:8000/' "$units/khs-app-api.container"` y usa 8002 en la URL del paso 6. El contenedor sigue escuchando en 8000.

```bash
systemctl --user daemon-reload
systemctl --user cat khs-app-api.service
systemctl --user start khs-app-worker.service khs-app-api.service
systemctl --user status --no-pager khs-db.service khs-app-migrate.service \
  khs-app-worker.service khs-app-api.service
```

Para clientes externos, publica la API mediante el proxy TLS autorizado de tu red.

| Unidad fuente | Resultado al arrancar |
|---|---|
| `khs-private.network`, `khs-pgdata.volume` | Puente interno con DNS para `postgres` y volumen persistente `systemd-khs-pgdata` |
| `khs-db.container` | PostgreSQL acepta conexiones TCP y comunica su estado saludable a systemd |
| `khs-app-migrate.container` | Ejecuta Alembic una vez y queda `active (exited)`. Un fallo bloquea API y worker |
| `khs-app-api.container`, `khs-app-worker.container` | Procesos de larga duración, iniciados tras la migración |
| `khs-app-.container.d/`, `khs-app-migrate.container.d/` | Los tres procesos comparten imagen, red, permisos y límites. La migración local espera a que PostgreSQL esté saludable |

Quadlet genera las unidades `.service` en cada arranque y en `daemon-reload`. `WantedBy=default.target` en API y worker activa el arranque automático con *linger*. Los contenedores usan `Pull=never` y los Quadlets omiten la espera de una conexión externa. El puente interno permite la comunicación local y restringe la salida. [Red interna de Podman](https://docs.podman.io/en/v5.4.2/markdown/podman-network-create.1.html#internal)

## 6. Probar el servicio sin Internet

```bash
url=http://127.0.0.1:8000
SERVICE_URL="$url" SERVICE_API_TOKEN="$(sed -n 's/^SERVICE_API_TOKEN=//p' "$cfg/app.env")" \
  python3 "$bundle/scripts/container_smoke.py"
curl -fsS "$url/health/live"
curl -fsS "$url/health/ready"
podman exec systemd-khs-db psql -U kiro -d kiro -Atc 'SELECT version_num FROM alembic_version'
```

La prueba espera la disponibilidad del worker, consulta las capacidades y envía tres trabajos, uno sin agente y dos con los agentes de ejemplo. Comprueba `SUCCEEDED` y el texto guardado en cada resultado. Espera el mensaje `API/worker/PostgreSQL/native-config smoke passed (explicitly simulated inference)`, salud `alive` y `ready`, y migración `0002` en esta revisión. Ejecuta esta prueba antes de personalizar los agentes o cambiar al motor real.

Para comprobar persistencia en la instalación inicial, reinicia API y worker, repite la prueba y consulta el total. En una base recién creada habrá seis trabajos.

```bash
systemctl --user restart khs-app-api.service khs-app-worker.service
SERVICE_URL="$url" SERVICE_API_TOKEN="$(sed -n 's/^SERVICE_API_TOKEN=//p' "$cfg/app.env")" \
  python3 "$bundle/scripts/container_smoke.py"
podman exec systemd-khs-db psql -U kiro -d kiro -Atc 'SELECT count(*) FROM jobs'
```

## 7. Opcional. Habilitar inferencia real con salida controlada

Este paso corresponde a servidores con una ruta autorizada hacia Kiro. Mantén el modo simulado en un recinto completamente aislado. Coordina DNS, confianza TLS y reglas de firewall o proxy con el administrador. La segunda red da una ruta de salida al worker. Las restricciones de destinos se aplican en el firewall o proxy.

Con la cola vacía, detén la API y el worker. Añade la segunda red y su *drop-in* en destino. PostgreSQL y la API conservan el puente interno.

```bash
systemctl --user stop khs-app-api.service khs-app-worker.service
cat > "$units/khs-uplink.network" <<'UNIT'
[Quadlet]
DefaultDependencies=false

[Network]
Driver=bridge
UNIT
install -d -m 700 "$units/khs-app-worker.container.d"
cat > "$units/khs-app-worker.container.d/30-egress.conf" <<'UNIT'
[Container]
Network=khs-uplink.network
UNIT
read -rsp 'Clave del proveedor Kiro: ' provider_key
printf '\n'
test -n "$provider_key"
printf 'KIRO_API_KEY=%s\n' "$provider_key" > "$cfg/worker.env"
unset provider_key
sed -i 's/^KHS_ENGINE=simulated$/KHS_ENGINE=kiro/' "$cfg/app.env"
```

Si necesitas un proxy, añade `HTTPS_PROXY` y `NO_PROXY` con sus valores reales a `worker.env`. Añade la línea siguiente a `app.env` para que API y worker carguen la misma política y el subproceso de Kiro reciba solo las variables autorizadas. La clave del proveedor pertenece exclusivamente a `worker.env`.

```dotenv
KHS_KIRO_PROXY_ENV_REFS={"HTTPS_PROXY":"env:HTTPS_PROXY","NO_PROXY":"env:NO_PROXY"}
```

Arranca, espera `ready` y ejecuta una petición real. Esta última consume cuota del proveedor. Espera HTTP 200 y texto en `choices[0].message.content`. El diagnóstico de la CLI por sí solo comprueba la versión y la presencia de la credencial.

```bash
systemctl --user daemon-reload
systemctl --user start khs-app-worker.service khs-app-api.service
curl -fsS --retry 20 --retry-all-errors --retry-delay 1 --max-time 3 "$url/health/ready"
podman exec systemd-khs-app-worker kiro-service diagnose
token=$(sed -n 's/^SERVICE_API_TOKEN=//p' "$cfg/app.env")
curl -fsS --max-time 180 -H @- -H 'Content-Type: application/json' \
  -d '{"model":"kiro","messages":[{"role":"user","content":"Responde en español con un saludo breve."}]}' \
  "$url/v1/chat/completions" <<< "Authorization: Bearer $token"
unset token
```

## 8. Operar, actualizar y recuperar

Consulta los registros de cada proceso con `journalctl --user -u khs-app-worker.service -n 100 --no-pager`. Sustituye el nombre por `khs-db.service`, `khs-app-migrate.service` o `khs-app-api.service`. Para una parada completa de mantenimiento con la cola vacía, usa el comando siguiente. Para arrancar, repite el comando del paso 5. El volumen nombrado conserva la base al recrear los contenedores.

```bash
systemctl --user stop khs-app-api.service khs-app-worker.service khs-app-migrate.service khs-db.service
```

**Antes de cambiar de versión**, prepara y verifica el nuevo paquete en la máquina conectada. En el servidor, detén la admisión de nuevos trabajos y deja al worker finalizar los pendientes. Repite el `SELECT` hasta que devuelva cero. Las solicitudes aceptadas guardan la versión de la CLI con la que deben ejecutarse.

```bash
systemctl --user stop khs-app-api.service
podman exec systemd-khs-db psql -U kiro -d kiro -Atc \
  "SELECT count(*) FROM jobs WHERE state IN ('QUEUED','RUNNING')"
```

Con la cola vacía, detén el worker y la unidad de migración, dejando PostgreSQL activo para el respaldo. Guarda el dump, la configuración, los ajustes locales de Quadlet y el paquete de la versión anterior. Conserva una copia fuera del servidor en el almacenamiento protegido de la organización. Este respaldo contiene secretos y datos de los usuarios.

```bash
systemctl --user stop khs-app-worker.service khs-app-migrate.service
backup="$base/backup-$(date -u +%Y%m%dT%H%M%SZ)"
install -d -m 700 "$backup"
podman exec systemd-khs-db pg_dump -U kiro -d kiro -Fc > "$backup/kiro.dump"
podman exec -i systemd-khs-db pg_restore --list < "$backup/kiro.dump" > "$backup/contenido.txt"
cp -a "$cfg" "$backup/config"
cp -a "$units" "$backup/quadlet"
podman image inspect --format '{{.Id}}' localhost/khs-service:offline > "$backup/service.id"
```

Para actualizar el servicio con PostgreSQL en la misma versión, importa el nuevo paquete con el paso 3 y conserva la configuración del paso 4. Actualiza las unidades del paso 5 incorporando tus ajustes locales, ejecuta `daemon-reload` y arranca API y worker. Haber detenido `khs-app-migrate` fuerza una nueva migración antes de aceptar peticiones. Repite la prueba correspondiente al motor. Un cambio de versión mayor de PostgreSQL requiere su propio procedimiento de migración.

Para volver atrás, detén API, worker y migración. Recupera la imagen y la caché del paquete anterior, selecciona su `service.id`, restaura su configuración y sus Quadlets. Si cambió el esquema, restaura el dump anterior en **una base nueva** y cambia el nombre de la base al final de `KHS_DATABASE_URL` en `app.env`. Mantén el volumen original hasta validar la recuperación. Esta restauración recupera los datos hasta el instante del respaldo.

```bash
restored="kiro_restore_$(date -u +%Y%m%d%H%M%S)"
podman exec systemd-khs-db createdb -U kiro "$restored"
podman exec -i systemd-khs-db pg_restore --exit-on-error --no-owner \
  -U kiro -d "$restored" < "$backup/kiro.dump"
```

Después de apuntar la aplicación a la base correcta, repite `daemon-reload`, el arranque y las comprobaciones de salud. En modo real, verifica también una respuesta del proveedor.

### Migrar un volumen local de PostgreSQL 17 a 19

Si el servidor externo ya ejecuta PostgreSQL 19, continúa con su guía de conexión. Este procedimiento corresponde a una base instalada anteriormente con el Quadlet local de PostgreSQL 17. La imagen 19 monta el volumen en `/var/lib/postgresql` y crea el clúster en `19/docker`. Los datos de la versión 17 requieren una restauración lógica o `pg_upgrade`. [Actualizaciones de versión mayor](https://www.postgresql.org/support/versioning/) · [Directorio de datos de la imagen oficial](https://github.com/docker-library/docs/blob/master/postgres/README.md#pgdata)

1. Drena la cola y realiza el respaldo del paso 8 con PostgreSQL 17 todavía activo. Conserva el paquete anterior, sus credenciales y su volumen. Anota la cantidad de trabajos o los identificadores que verificarás tras restaurar. La API, el worker y la migración deben permanecer detenidos durante el cambio.
2. Detén la base y su unidad de volumen con `systemctl --user stop khs-db.service khs-pgdata-volume.service`. Importa el paquete local de PostgreSQL 19 e instala sus Quadlets como en los pasos 3 y 5. Espera a restaurar los datos antes de arrancar la aplicación.
3. Asigna un **volumen nuevo y vacío** a la base 19. Este ejemplo usa `khs-pgdata-19`. Comprueba primero con `podman volume ls` que ese nombre esté libre. Conserva este ajuste al actualizar.

```bash
install -d -m 700 "$units/khs-pgdata.volume.d"
printf '[Volume]\nVolumeName=khs-pgdata-19\n' > "$units/khs-pgdata.volume.d/30-pg19.conf"
systemctl --user daemon-reload
systemctl --user start khs-db.service
podman exec -i systemd-khs-db pg_restore --exit-on-error --single-transaction --no-owner \
  -U kiro -d kiro < "$backup/kiro.dump"
podman exec systemd-khs-db psql -U kiro -d kiro -Atc 'SHOW server_version'
podman exec systemd-khs-db psql -U kiro -d kiro -Atc 'SELECT count(*) FROM jobs'
```

4. Compara los datos restaurados con el respaldo. Arranca `khs-app-worker.service` y `khs-app-api.service` y verifica `/health/ready` antes de admitir tráfico. Para volver a 17 antes de aceptar nuevas escrituras, detén las unidades, recupera las definiciones anteriores con su volumen original y recarga systemd.

## Diagnóstico rápido

| Síntoma | Qué comprobar |
|---|---|
| `Unit ... not found` | Comprueba que estás en la sesión del usuario de servicio, que copiaste también `khs-app-.container.d` y que ejecutaste `daemon-reload`. Ejecuta el generador en modo diagnóstico como se indica abajo |
| Imagen ausente con `Pull=never` | Usa `podman image inspect localhost/khs-service:offline` y `podman image inspect localhost/khs-postgres:19.0-bookworm` desde la misma cuenta que importó el paquete |
| Caché ausente, inválida o permiso denegado | Revisa `ARCH`, `runtime-info`, el contenido de `$base/runtime-cache`, permisos de ejecución del montaje, etiquetas SELinux y mapeo de UID. Importa la caché de esa misma revisión |
| Falla PostgreSQL o la migración | Consulta ambas unidades en el journal. Comprueba espacio, salud TCP y que la URL en `app.env` concuerde con la contraseña del rol. Cambiar `postgres.env` por sí solo no rota la contraseña de un volumen ya inicializado |
| `/health/ready` devuelve 503 | Revisa el estado de la migración, el registro del worker y que ambos procesos compartan configuración, agentes y motor. La API espera el latido de un runner compatible |
| HTTP 401 o fallo al llamar a Kiro | Para HTTP usa el token del consumidor. Para el proveedor revisa la clave del worker, su segunda red, la ruta, DNS, TLS y el proxy. En el motor simulado prueba `/v1/jobs` |

En Debian puedes revisar las unidades generadas sin arrancar contenedores con el comando siguiente. En otras distribuciones, localiza el generador de Podman bajo `system-generators` o `user-generators`. [Referencia de errores del servicio](errors.md)

```bash
QUADLET_UNIT_DIRS="$units" /usr/lib/systemd/system-generators/podman-system-generator --user --dryrun
```

**Verificación con PostgreSQL 19.0.** En Debian 13 x86_64 con Podman rootless 5.4.2, la API y el worker completaron tres trabajos simulados. Tras recrear el contenedor de PostgreSQL con su volumen original, los tres trabajos seguían disponibles. La segunda ejecución elevó el total a seis y se recuperaron los seis desde un respaldo en una base nueva. También se restauró un respaldo de PostgreSQL 17 en un clúster 19 vacío y se comprobó el esquema `0002` y un registro de la aplicación. [Registro de pruebas](verification.md)
