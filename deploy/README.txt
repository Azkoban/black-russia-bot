Скрипты деплоя — см. ../HOSTING.txt

  install.sh       первичная установка на Ubuntu (root)
  update.sh        git pull + pip + systemctl restart
  start.sh         ручной запуск для отладки
  preflight.py     проверка .env и файлов карт/финок
  br-bot.service   шаблон systemd
  push_github.ps1  первый push с Windows
  NOTIFY_REVIEW.txt  как уведомить владельца о готовности к ревью
                     (python ../notify_creator.py "<title>")
