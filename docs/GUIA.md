# Guía del gestor de copias

[English version](GUIDE.md)

La app decide cuándo copiar cada máquina y le pide a Proxmox que lance su backup en el almacenamiento que elijas. **No copia ni mueve archivos, ni se conecta a ese almacenamiento:** solo habla con Proxmox. Al instalarla queda en **modo simulación**: enseña lo que haría, pero no copia ni borra nada.

> Las pruebas automáticas usan un Proxmox simulado. Empieza en simulación y sigue después con una sola máquina.

> **Más fácil desde el panel:** instala primero la app (paso 2), entra y abre el **asistente** (Ajustes, Conexión con Proxmox). Te da las órdenes ya rellenas para copiar, te guía hasta conectar y comprueba los permisos. En ese caso puedes saltarte el paso 1 y la parte de conexión del paso 3.

## 1. Crear el usuario en Proxmox

En la consola de tu servidor Proxmox, cambia `ALMACENAMIENTO` por el nombre que tiene en Proxmox el almacenamiento donde quieres las copias (lo ves en **Centro de datos, Almacenamiento**) y ejecuta:

```sh
pveum role add CopiasMaquinas --privs "VM.Audit VM.Backup"
pveum role add CopiasAlmacen --privs "Datastore.Audit Datastore.AllocateSpace"
pveum role add CopiasNodos --privs "Sys.Audit"
pveum user add copias@pve --comment "Gestor de copias"
pveum acl modify /vms --users copias@pve --roles CopiasMaquinas
pveum acl modify /storage/ALMACENAMIENTO --users copias@pve --roles CopiasAlmacen
pveum acl modify /nodes --users copias@pve --roles CopiasNodos
pveum user token add copias@pve app --privsep 0
```

La última orden enseña la clave del token **una sola vez**. Guárdala para el paso 3 y no la mandes por ningún chat.

Este usuario no puede encender, apagar ni configurar máquinas. Proxmox usa el mismo permiso para copiar y para restaurar, así que guarda bien la clave.

## 2. Crear el contenedor e instalar

1. En Proxmox, crea un contenedor (CT) sin privilegios con la plantilla de **Debian 13**: 1 CPU, 512 MB de memoria y 4 GB de disco. Deja marcada la opción «Nesting» y ponle una IP fija.
2. Copia el archivo `install.sh` a tu servidor Proxmox.
3. En la consola del servidor, cambia `120` por el ID del contenedor:

```sh
pct push 120 install.sh /root/install.sh
pct enter 120
```

4. Ya dentro del contenedor:

```sh
bash /root/install.sh
```

Te preguntará el puerto, el usuario, la zona horaria, la IP de tu nginx y la contraseña del panel. Al terminar te enseña la dirección para entrar.

El instalador usa el idioma del sistema, o inglés si no es español ni inglés. Para elegirlo tú, añade `--language es` o `--language en`. El idioma de la app se cambia cuando quieras en la cabecera del panel, y vale también para el historial, la auditoría y los avisos.

Si sale `invalid option nameset: pipefail`, el archivo ha pasado por Windows y tiene otros saltos de línea. Desde la versión 0.2.2 se corrige solo. Con una anterior, arréglalo así y vuelve a ejecutarlo:

```sh
sed -i 's/\r$//' /root/install.sh
```

## 3. Conectar con Proxmox

Entra en el panel y ve a **Ajustes**:

1. **Conexión con Proxmox:** la IP del servidor, el puerto 8006, `copias@pve!app` y la clave del token. Guarda.
2. **Huella del certificado:** compárala con la que enseña Proxmox en tu servidor, «Certificados». Si coincide, confírmala.
3. **Probar conexión**, y después elige el almacenamiento. Vale cualquiera que ya tengas dado de alta en Proxmox y admita copias. Solo salen los que el usuario puede ver, es decir, los del paso 1.
4. **Horario y frecuencia:** de fábrica revisa todos los días a las 03:00 y copia cada 7 días las máquinas siempre encendidas.
5. **Telegram** (opcional):
   - Habla con `@BotFather`, crea un bot con `/newbot` y copia su clave.
   - Escribe cualquier cosa a tu bot.
   - Consigue el número de tu chat, por ejemplo con `@userinfobot`.
   - Guarda los dos datos y envía el mensaje de prueba.

### Detrás de tu nginx

```nginx
location / {
    proxy_pass http://IP-DEL-CONTENEDOR:8080;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

Pon la IP de nginx en **Ajustes, Panel**. Sin ella, para la app todos entran desde la misma dirección, y los intentos fallidos de otro te bloquearían a ti.

En el firewall, deja entrar al puerto del panel solo desde nginx y desde tu red.

## 4. Pasar de la simulación al modo real

1. **Simulación:** déjala unos días. En **Historial**, cada revisión explica qué haría con cada máquina y por qué. No quites todavía la automatización de Proxmox.
2. **Prueba:** en Ajustes, elige una sola máquina. La app actúa de verdad solo en ella. Copia, comprueba y **restaura** la copia siguiendo el paso 6. Prueba también un contenedor, no solo una máquina virtual.
3. **Real:** cuando estés conforme, marca el modo real y quita la automatización diaria de Proxmox.

### Las copias que ya tenías

La app no borra sin permiso las copias que no hizo ella. En **Copias** verás las que sobran y marcarás las que se pueden borrar. Si más adelante quieres que lo haga sola, hay una casilla en Ajustes.

## 5. Uso diario

| Pantalla | Para qué |
| --- | --- |
| Máquinas | Ver qué hará con cada una y por qué, copiar ahora, excluir o cambiar su frecuencia |
| Copias | Proteger, desproteger o borrar a mano |
| Historial | Resultado de cada revisión y de cada copia |
| Analíticas | Tamaños, tiempos, fallos y espacio ocupado de los últimos 30 días, por día y por máquina |
| Auditoría | Quién hizo qué, cuándo y con qué resultado |

Cosas que conviene saber:

- **De fábrica se conserva solo la última copia** de cada nombre e ID. En Ajustes, «Qué copias se conservan», puedes guardar también varias anteriores. Lo que sobra se borra cuando la nueva ha terminado bien y aparece en el almacenamiento.
- **Las protegidas van aparte.** No se borran nunca solas, y hacer una copia protegida no borra la normal. Proxmox permite 5 por máquina a este usuario, salvo que subas el límite en el almacenamiento.
- **Si Proxmox termina con avisos** (`WARNINGS`), la app guarda las dos copias y te lo dice. La siguiente copia buena limpia las anteriores.
- **Notas en Proxmox.** Cada copia se guarda con el nombre de la máquina, su ID y la hora que Proxmox registra para esa copia, en la zona horaria de Ajustes: `servidor-web, 105, 2026-12-23 15:12:00`. Las copias hechas antes de la versión 0.8.2 conservan la nota que tenían.
- **Si cambias el nombre de una máquina**, cuenta como otra. Las copias con el nombre viejo solo se borran a mano.
- **Cuándo lee Proxmox.** Solo antes de cada revisión, antes de cada copia y al pulsar «Actualizar». No consulta nada de fondo: la cabecera dice de cuándo son los datos. Lo que haya pasado entre medias lo sabe por el registro de tareas de Proxmox, haga el tiempo que haga de la última lectura. Si Proxmox ya ha borrado parte de ese registro, o hay un servidor del clúster apagado, la app tiene dudas y copia.
- **Cuándo empieza una copia.** Solo en la revisión programada, en un reintento, o si pulsas «Revisar y copiar ahora» o «Copiar ahora». Las copias van en cola, de una en una, así que la última puede empezar bastante después. Si excluyes una máquina, sale de la cola la copia automática que esperaba.
- **El historial, la auditoría y las analíticas guardan 30 días.** Lo anterior se borra solo. Las copias no dependen de eso.
- **Ante la duda, copia.** Si faltan registros para saber si una máquina se ha usado, hace la copia.
- **¿Por qué quiere copiarla?** En Máquinas, abre «Opciones»: verás el último uso que consta y qué opción de la configuración es distinta de la que guarda la copia.

Dentro del contenedor tienes estas órdenes:

```sh
pbo estado      # ¿está funcionando?
pbo registro    # últimos mensajes
pbo reiniciar
pbo clave       # cambiar la contraseña si la has olvidado
```

**Actualizar:** ejecuta el instalador nuevo igual que la primera vez. Conserva tus datos y, si la versión nueva no arranca, vuelve a la anterior.

**Desinstalar:** `bash /root/install.sh --desinstalar`. No toca las copias que ya hay en Proxmox.

## 6. Restaurar una copia

Se hace desde Proxmox, así que funciona aunque la app no esté.

### Para probar, sin tocar la original

1. En Proxmox, abre el almacenamiento de las copias y entra en **Copias de seguridad** (Backups).
2. Elige la copia y pulsa **Restaurar**.
3. Escribe un **ID que no exista**, elige el disco local y marca **Único** (Unique) si aparece. No marques «Iniciar después de restaurar».
4. Antes de encenderla, desconecta su red: en **Hardware**, tarjeta de red, marca **Desconectar**. En un contenedor está en **Red**.
5. Enciéndela y comprueba que tus datos están.
6. Cuando termines, apágala y elimínala. **Comprueba dos veces que es el ID de prueba.**

### Para recuperar una máquina de verdad

- **Si la original ya no existe**, restaura con su mismo ID.
- **Si todavía existe**, es más seguro restaurar con otro ID, comprobarla y apagar después la original. Restaurar encima **borra el contenido actual**.

## 7. Si algo falla

| Lo que ves | Qué hacer |
| --- | --- |
| «Proxmox rechaza el token» | Está mal escrito, borrado o caducado. Crea otro y ponlo en Ajustes |
| «El certificado de Proxmox no es el que confirmaste» | Proxmox lo renueva cada cierto tiempo. Compara la huella y confírmala otra vez |
| «Le falta un permiso» | Repasa el paso 1, sobre todo el nombre del almacenamiento |
| «El almacenamiento no está conectado» | Mira ese almacenamiento en Proxmox. La app sigue sola cuando vuelva |
| Un contenedor falla con «Permission denied» | Le pasa a Proxmox con algunos almacenamientos de red (SMB o NFS), no a la app. Añade `tmpdir: /var/tmp` a `/etc/vzdump.conf` en el servidor |

## 8. Dónde están los datos

En `/var/lib/pbo`, dentro del contenedor, en archivos JSON: `ajustes.json`, `claves.json`, `estado.json`, `espacio.json` (lo que ocupan las copias cada día), `lectura.json` (la última lectura de Proxmox), y un `historial` y una `auditoria` por mes, con un registro JSON en cada línea.

Las claves están en un archivo que solo puede leer la app, pero sin cifrar. Quien entre como administrador en el contenedor, o abra una copia de ese contenedor, podría verlas.
