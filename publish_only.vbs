' Выкладывает уже собранный dist на GitHub Pages без новой проверки серверов.
' Запускается планировщиком каждые 10 минут: во время «волн» блокировки GitHub
' проверка успевает отработать, а публикация ждёт окно и уходит, как только оно есть.
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
sh.Run """" & fso.GetParentFolderName(WScript.ScriptFullName) & "\refresh.bat"" --publish-only", 0, False
