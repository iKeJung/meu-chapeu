Play = {"name": "play",
        "description": "Stream some audio",
        "integration_types": [0],  # GUILD
        "contexts": [0],           # GUILD
        "options": [{"type": 3,    # STRING
                     "name": "query",
                     "description": "YouTube or SoundCloud link, YouTube search, or sc: followed by a SoundCloud search",
                     "required": True,
                     "autocomplete": False}]}
