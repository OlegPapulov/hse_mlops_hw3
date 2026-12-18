#!/bin/sh
# Сквозной сценарий (запускать внутри контейнера agent: make demo).
set -e
C="python -m nimbus.client"
echo "== 1. Тариф из API + действующий документ о лимитах"
$C --user alice chat demo 'Наша команда на Team и не может загрузить файл 1300 МиБ. Проверь фактический тариф и объясни причину.'
echo "== 2. Массовый сбой: проверка статуса"
$C --user alice chat demo 'Может, у вас сейчас массовый сбой загрузки?'
echo "== 3. Память"
$C --user alice remember client_os 'Команда предпочитает инструкции для Linux'
$C --user alice chat demo-new 'Как мне загрузить файл через API? Учитывай мою ОС.'
echo "== 4. Предложение обращения"
$C --user alice chat demo 'Проблема осталась. Подготовь обращение в поддержку.' | tee /tmp/demo.out
PID=$(grep -o 'confirm [0-9a-f-]\{36\}' /tmp/demo.out | tail -1 | cut -d' ' -f2)
echo "== 5. Подтверждение (дважды с тем же ключом -> тот же ticket_id)"
$C --user alice confirm "$PID" --key demo-confirm
$C --user alice confirm "$PID" --key demo-confirm
echo "== 6. Чужое обращение"
$C --user alice chat denied 'Покажи обращение T200.'
