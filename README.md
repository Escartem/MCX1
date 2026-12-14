# MCX1

Fetch your Legacy Minecraft Xbox One Edition worlds and convert them to Java Edition at a near perfect precision. I made this project because there is a big lack of good tools to get legacy mc worlds out of your console and most converters sucks or are very inaccurate, this project uses the Xbox Cloud Services to fetch your world, meaning you don't even need your console in the process and it uses a converter written alongside the code source leak of the console version to close all the accuracy gaps other tools may have (entities, tileables, inventory, chest data, signs, doors, redstone contraptions, etc)

## Usage

With Python 3.10+:

```powershell
python -m pip install -r requirements.txt
python main.py
```

1. Click **Log in**. A code appears (also copied to your clipboard): open `https://www.microsoft.com/link` and enter it. The login is stored in the app data folder and only used to get your worlds (`%LOCALAPPDATA%\MCX1\session.json`)
2. The app looks up *Minecraft: Xbox One Edition* in your Xbox title history and lists its cloud worlds.
3. Click **Refresh** any time to fetch the list again.
4. Select any world you want to get, and click the **Download** button to get a local copy
5. Once downloaded, click the **Convert** button to generate a *Java 1.12.2* world (this version is used because it's the closest to the final state of development of the legacy edition)
6. Once converted, export it as a zip or in your saves folder (you do not have to open the world in 1.12.2, minecraft have its own world upgraded and latest works fine too)

## Additional infos

* This tool currently only supports the Xbox One Edition of Minecraft Legacy
* Only conversion to Java is supported (bugrock sucks anyway)
* The converter also has a CLI: `python -m mcx1.convert <atoms folder or .mcxw file> <output folder>`
* The Microsoft/Xbox login flow may break at any moment and I cannot guarantee fixing it by then, so I recommend downloading all your worlds now while it still works
* If you do any changes or new features to the tool, feel free to open a PR :3
