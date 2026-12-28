# RSI2 y Breakout20 en una VM Ubuntu

## Crear la VM en Oracle Cloud Always Free

1. Crea una cuenta en [Oracle Cloud Free Tier](https://www.oracle.com/cloud/free/) y entra en la consola.
2. Ve a **Compute > Instances > Create instance** en la región principal de tu cuenta.
3. Elige una imagen Ubuntu 22.04 o 24.04 compatible con el tipo de VM.
4. Selecciona un tipo marcado **Always Free eligible**, por ejemplo `VM.Standard.E2.1.Micro` o `VM.Standard.A1.Flex` (Ampere A1),
   según la capacidad disponible y dentro de los límites de Always Free.
5. Agrega tu clave SSH pública al crear la instancia. Para conectarte directamente, asígnale una IP pública y limita el acceso SSH (TCP 22) a tu IP.
   Los bots no necesitan puertos entrantes: solo hacen conexiones HTTPS salientes.
6. Conéctate con `ssh ubuntu@IP` (reemplaza `IP` por la IP pública de la VM).
7. Ejecuta `sudo apt update` y, si hace falta, `sudo apt install git`.
8. Ejecuta `git clone https://github.com/matisaanchezz/day-trader-skill.git` y `cd day-trader-skill`.
   Continúa con los pasos de instalación de abajo.

En una VM propia (por ejemplo, Oracle Cloud Always Free), el timer ejecuta
RSI2 y Breakout20 en ese orden, de lunes a viernes a las **09:32 de Nueva York**
(con cambio automático de horario). No recupera ejecuciones perdidas cuando
la VM está apagada. Si el reloj de Alpaca indica que el mercado está cerrado,
por ejemplo en un feriado, no ejecuta los bots.

Desde la raíz del repositorio en Ubuntu con systemd:

```sh
sudo apt-get install python3 tzdata
sudo bash trader-broker/vm/install.sh
sudoedit /etc/day-trader-daily/alpaca.env
```

Usa las claves de una cuenta **Alpaca Paper** dedicada en
`APCA_API_KEY_ID` y `APCA_API_SECRET_KEY`. No las pegues en la terminal ni en
el repo. El instalador habilita el timer y conserva la configuración al
reinstalar. El archivo es de root con permisos `0600`. La dirección debe
seguir siendo `https://paper-api.alpaca.markets`.

## Migrar desde otra instalación

Si ya corrías los bots con la misma cuenta Paper, mantén la VM en
`dry-run` mientras migras. Deshabilita la programación anterior y comprueba
que no quede ningún bot ejecutándose antes de copiar el estado. Los bots no
adoptan posiciones de Alpaca sin su registro local: si se pierde ese estado,
la VM no evaluará las salidas de esas posiciones.

En el equipo anterior, busca `rsi2.json`, `breakout20.json` y, si existe,
`entry-reservations.json` en
`$HOME/.local/state/day-trader-skill/<ID_DE_CUENTA>`, usando el `HOME` del
usuario que ejecutaba los bots. El ID es el campo `id` de la cuenta Paper de
Alpaca. Si usabas `--state`, toma el registro del bot de esa ruta en lugar
de la predeterminada; las reservas siguen en el directorio de la cuenta.

Haz una copia de respaldo y transfiere esos JSON a un directorio privado
de la VM. Usa los nombres de abajo para los registros de cada bot y no
copies los archivos de lock. Ajusta las dos primeras variables:

```bash
account_id='ID_DE_CUENTA'
src="$HOME/migracion/$account_id"
state_home=/var/lib/day-trader-daily
dst="$state_home/.local/state/day-trader-skill/$account_id"

sudo install -d -o day-trader-daily -g day-trader-daily -m 0700 \
    "$state_home" "$state_home/.local" "$state_home/.local/state" \
    "$state_home/.local/state/day-trader-skill" "$dst"
for file in rsi2.json breakout20.json entry-reservations.json; do
    if [ -f "$src/$file" ]; then
        sudo install -o day-trader-daily -g day-trader-daily -m 0600 "$src/$file" "$dst/$file"
    fi
done
```

Si la VM ya tiene estado en ese destino, respáldalo y revisa las diferencias
antes de sobrescribirlo. Confirma que no falten registros de posiciones u
órdenes de los bots en la cuenta Paper. Si falta alguno, concilia la cuenta
antes de habilitar `paper`. No vuelvas a activar el runner anterior.

## Validar y habilitar

Con `DAILY_BOTS_MODE=dry-run` (valor inicial), prueba durante la sesión:

```sh
sudo systemctl start day-trader-daily.service
sudo journalctl -u day-trader-daily.service -n 60 --no-pager
systemctl list-timers day-trader-daily.timer
```

Busca el inicio y fin de los dos bots en el journal. Con el mercado cerrado
solo se comprueba el reloj. Para probar ambos sin claves, red ni órdenes:

```sh
HOME="$(mktemp -d)" python3 -B trader-broker/vm/run_daily.py --replay tests/fixtures/trader-broker/daily_replay.json
```

Cuando quieras habilitar órdenes **simuladas**, cambia `DAILY_BOTS_MODE` a
`paper` en el mismo archivo. Cada bot recibe por defecto una asignación
del 50% del equity (`RSI2_ALLOCATION_PCT=0.50`,
`BREAKOUT20_ALLOCATION_PCT=0.50`). Los valores son fracciones mayores que 0
y de hasta 1. El servicio lee la configuración al comenzar, sin recargar
systemd. Conserva el estado de ambos bots en `/var/lib/day-trader-daily`.
Si falla el primero, el segundo no arranca; revisa el journal antes de
reintentar. El horario de entrada de los bots sigue limitado por el reloj
de mercado, incluso si inicias el servicio manualmente.

Cada entrada se envía como orden límite al ask de apertura más 0,10%, espera
hasta 30 segundos el fill y cancela lo que no se haya ejecutado. La cantidad
se calcula con ese precio límite, por lo que el riesgo planificado por entrada
sigue en 1% como máximo. Si ya instalaste los bots, vuelve a ejecutar el
instalador para actualizar `/opt/day-trader-daily`.

Para pausar, desactiva el timer con
`sudo systemctl disable --now day-trader-daily.timer`. Si ya se ejecutó el
servicio alguna vez, también puedes crear el interruptor con
`sudo touch /var/lib/day-trader-daily/STOP` y quitarlo para reanudar. El
interruptor se verifica antes de cada bot: no interrumpe uno ya iniciado
ni modifica órdenes o posiciones existentes.

**Live no está habilitado.** Cambiar las claves o la URL hoy no activa
órdenes reales; el código rechaza el endpoint Live. Tras una habilitación
explícita en una versión futura, la configuración de Alpaca se actualizaría
en el mismo archivo de la VM, sin cambiar el timer ni reinstalar por cada
rotación de claves.
