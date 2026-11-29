# Instalar con Quadlet y un servidor PostgreSQL existente

Elige esta variante si PostgreSQL ya corre en otro servidor. Quadlet administra la migración, la API y el worker. Los tres se conectan por TCP y TLS a una base dedicada en tu instancia. El paquete incluye la imagen de la aplicación y omite la imagen de PostgreSQL, el volumen de datos y `khs-db.service`. Puedes ejecutar trabajos simulados en una LAN sin Internet. La inferencia real requiere además salida autorizada del worker hacia Kiro.

## 1. Preparar la base y el paquete

Pide al DBA el **nombre DNS que figura en el certificado**, el puerto, la base, el rol de la aplicación y la CA en formato PEM. Esta variante se verificó con PostgreSQL 19.0. Puedes confirmar la versión de tu servidor con `SHOW server_version;` en esa base. El servidor debe escuchar en la interfaz privada. Autoriza en el firewall y en `pg_hba.conf` o su equivalente las conexiones TLS desde el origen que ve PostgreSQL para este host Podman. Comprueba DNS y ruta desde la red de los contenedores. Limita la salida de esa red a los destinos privados aprobados. [Verificación TLS de PostgreSQL](https://www.postgresql.org/docs/19/libpq-ssl.html)

Para una instalación nueva sobre un servidor compartido, el DBA puede ejecutar lo siguiente en `psql` **si todavía no existen** la base y el rol. Alembic crea sus tablas en la base seleccionada. El rol necesita conexión y permisos para crear y modificar los objetos del esquema de aplicación. En PostgreSQL 19, el propietario de una base nueva tiene esos permisos en el esquema `public` con la configuración predeterminada. Si el sitio restringe ese esquema, confirma los permisos con el DBA. El rol del servicio puede operar sin privilegios de superusuario.

```sql
CREATE ROLE kiro_svc LOGIN;
\password kiro_svc
CREATE DATABASE kiro OWNER kiro_svc;
```

En la **máquina conectada**, ejecuta este comando en Bash antes de preparar el paquete. Después sigue los pasos 1 a 3 de la guía general, incluido el SHA-256 y la importación en destino. Al importar, comprueba que aparece `PostgreSQL: external`. [Preparación e importación del paquete](podman-quadlet-air-gapped.md#2-preparar-el-paquete-en-la-máquina-conectada)

```bash
export KHS_POSTGRES_MODE=external
```

## 2. Configurar la conexión en el servidor de la aplicación

Continúa en la misma sesión que usaste al importar. El paso 3 anterior define `bundle`, `cfg`, `units` y `base`. Estos comandos son para la primera instalación. Conserva la configuración y los secretos al actualizar.

```bash
set -euo pipefail
umask 077
test "$(cat "$bundle/POSTGRES_MODE")" = external
mkdir -p "$HOME/.config"
mkdir -m 700 "$cfg"
cp "$bundle/examples/service.json" "$cfg/service.json"
cp -R "$bundle/examples/kiro" "$cfg/kiro"
read -erp 'Ruta al PEM de la CA de PostgreSQL: ' ca_file
install -m 600 "$ca_file" "$cfg/pg-ca.pem"
{
  printf 'SERVICE_API_TOKEN=%s\n' "$(openssl rand -hex 32)"
  printf '%s\n' 'KHS_ENGINE=simulated' 'KHS_CLI_BOOTSTRAP=offline'
} > "$cfg/app.env"
: > "$cfg/worker.env"
```

Introduce el FQDN del servidor (por ejemplo, `pg01.infra.empresa`), el puerto y las credenciales que entregó el DBA. `127.0.0.1` dentro de cada contenedor apunta al propio contenedor. El siguiente bloque pide la contraseña sin eco, codifica los caracteres especiales y escribe la URL en un archivo privado. El token HTTP de `app.env` se entrega por separado a los clientes de la API.

```bash
read -rp 'FQDN del servidor PostgreSQL: ' pg_host
read -rp 'Puerto [5432]: ' pg_port
read -rp 'Base [kiro]: ' pg_db
read -rp 'Rol [kiro_svc]: ' pg_role
python3 - "$cfg/db-url" "$pg_host" "${pg_port:-5432}" "${pg_db:-kiro}" "${pg_role:-kiro_svc}" <<'PY'
from getpass import getpass
from pathlib import Path
import sys
from urllib.parse import quote, urlencode

path, host, port, db, role = sys.argv[1:]
if not host or not 1 <= int(port) <= 65535:
    raise SystemExit("Revisa el FQDN y el puerto.")
password = getpass("Contraseña de PostgreSQL: ")
if not password:
    raise SystemExit("Se requiere la contraseña del rol.")
params = urlencode(dict(sslmode="verify-full", sslrootcert="/config/pg-ca.pem", connect_timeout=8))
url = (f"postgresql+psycopg://{quote(role, safe='')}:{quote(password, safe='')}"
       f"@{host}:{port}/{quote(db, safe='')}?{params}")
Path(path).write_text(url + "\n")
PY
chmod 600 "$cfg/db-url" "$cfg/"*.env
```

El *drop-in* compartido monta el archivo y la CA en modo de solo lectura para migración, API y worker. `KHS_DATABASE_URL_FILE=/config/db-url` indica a los tres dónde leer la conexión. `sslmode=verify-full` comprueba la cadena de confianza y el nombre del servidor. Si el DBA exige certificados de cliente, añade los montajes privados de certificado y clave al mismo *drop-in* y sus rutas internas como `sslcert` y `sslkey` en la URL. [Unidades de la variante externa](../deploy/quadlet-external/)

## 3. Arrancar y verificar sobre la base externa

Instala las unidades en un directorio nuevo de Quadlet. Si ya tienes el perfil con PostgreSQL local, consulta la sección de cambio de instalación antes de activar estos archivos. La API usa el puerto local 8000. Si está ocupado, cambia el puerto del host en `PublishPort` antes de recargar systemd y en la variable `url` de la prueba.

```bash
install -d -m 700 "$(dirname "$units")"
mkdir -m 700 "$units"
cp -R "$bundle/quadlet/." "$units/"
systemctl --user daemon-reload
systemctl --user start khs-app-migrate.service
systemctl --user start khs-app-worker.service khs-app-api.service
systemctl --user status --no-pager khs-app-migrate.service khs-app-worker.service khs-app-api.service
```

Espera `active (exited)` en la migración y `active (running)` en API y worker. Ejecuta la siguiente prueba en la instalación inicial con los agentes de ejemplo y motor simulado. Envía tres trabajos a través de la API y comprueba los resultados almacenados. El diagnóstico debe mostrar `database: reachable`, `migration: 0002` en esta revisión y `runner_ready: true`.

```bash
url=http://127.0.0.1:8000
SERVICE_URL="$url" SERVICE_API_TOKEN="$(sed -n 's/^SERVICE_API_TOKEN=//p' "$cfg/app.env")" \
  python3 "$bundle/scripts/container_smoke.py"
curl -fsS "$url/health/ready"
podman exec systemd-khs-app-worker kiro-service diagnose
```

Si falla la migración, consulta `journalctl --user -u khs-app-migrate.service -n 80 --no-pager`. Para un timeout revisa DNS, ruta y firewall. Para un error TLS comprueba la CA y el FQDN del certificado. Para rechazo de acceso revisa rol, contraseña, `pg_hba.conf` y permisos de esquema con el DBA. Tras corregir la causa, repite los dos comandos `start`. Esto también aplica cuando el host de la aplicación arranca antes de que la base esté disponible.

En la prueba de esta variante, los tres procesos usaron un PostgreSQL 19.0 independiente con un rol sin privilegios de superusuario. La sesión negoció TLS 1.3 y rechazó un nombre de servidor incorrecto. La migración alcanzó `0002`, los tres trabajos simulados terminaron correctamente y PostgreSQL siguió disponible al detener las unidades de la aplicación.

Para activar el motor real, conserva la conexión de los tres componentes a la LAN. La red `khs-db-access` ya admite rutas. Autoriza la salida del worker mediante el proxy o las reglas de tu sitio, configura `KIRO_API_KEY` en `worker.env`, cambia `KHS_ENGINE=kiro` en `app.env` y reinicia API y worker con la cola vacía. Puedes usar la prueba de chat y las referencias de proxy de la guía general. La creación de `khs-uplink.network` en esa guía corresponde únicamente al perfil con base local. [Prueba de inferencia real](podman-quadlet-air-gapped.md#7-opcional-habilitar-inferencia-real-con-salida-controlada)

## 4. Mantenimiento y cambio de instalación

- **Parar la aplicación.** Ejecuta `systemctl --user stop khs-app-api.service`, espera a que se vacíe la cola y después ejecuta `systemctl --user stop khs-app-worker.service khs-app-migrate.service`. El DBA puede comprobar la cola en la base dedicada con `SELECT count(*) FROM jobs WHERE state IN ('QUEUED','RUNNING');`. El servidor PostgreSQL sigue atendiendo a las demás aplicaciones.
- **Actualizar.** Con los procesos detenidos, pide al DBA un respaldo recuperable de la base y conserva una copia privada de la configuración, la CA y las unidades. Importa un nuevo paquete `external`, actualiza las unidades preservando los ajustes del sitio, recarga systemd y repite el arranque del paso 3. Detener previamente la unidad de migración permite que Alembic se ejecute para la nueva revisión.
- **Recuperar.** Si hay que revertir un cambio de esquema, el DBA puede restaurar el respaldo en otra base. Apunta `db-url` a esa base, recupera la imagen y la caché de la revisión correspondiente y repite las verificaciones. La copia y restauración de PostgreSQL se realizan con las herramientas y credenciales del servidor de base de datos.
- **Pasar de la variante con PostgreSQL local a la externa.** Detén la admisión de trabajos, drena la cola y detén el worker y la migración. Respalda la base local y restaura los datos bajo el rol apropiado en una base dedicada del servidor externo. Después detén la unidad local `khs-db.service` y mueve sus Quadlets y *drop-ins* anteriores a un respaldo **fuera** de los directorios que lee el generador. Instala el perfil externo en un directorio limpio y conserva el volumen original hasta verificar la recuperación. Si los clientes ya usan el servicio, conserva sus tokens, agentes y políticas.
