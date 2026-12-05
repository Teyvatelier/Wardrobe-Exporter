# Wardrobe Exporter for Blender

Install the release ZIP via **Edit → Preferences → Add-ons → Install from Disk…** and enable the add-on. Start with a game-ready outfit model.

## Turn collections into switches

In Blender’s Outliner (the object list), create a collection called **Outfit**. Inside it, create **Accessories**, then create two collections inside **Accessories**. Drag the glasses object into **Glasses** and leave **None** empty.

```text
Outfit
├── HuTaoBody — Shirt          (object, always visible)
└── Accessories               (collection, becomes a switch)
    ├── None                  (empty collection)
    └── Glasses               (collection)
        └── HuTaoBody — Frames (glasses object)
```

Wardrobe will show an **Accessories** menu with **None** and **Glasses**. The shirt stays visible in both looks. For a second independent switch, add another collection alongside **Accessories**, such as **Skirt Length**, with **Short** and **Long** inside. The names you give these collections appear in Wardrobe.

## Preview and export

1. In the 3D Viewport, press **N** and open **Wardrobe**. Set **Outfit Collection** to **Outfit**.
2. Under **Outfit Preview in Blender**, switch between **None** and **Glasses**. Once you like the starting look, click **Set Current Look as Default** and save the scene.
3. In **Character File**, select the character’s `hash.json`. Keep its matching `*-vb0*.txt` files beside it. Click **Export Outfit ZIP**, then open that ZIP in Wardrobe with **Import outfit**.
