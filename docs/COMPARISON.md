# SEM, evcc, EMHASS and openWB

All four help you use more of your own solar. They solve it in different
ways. This page says where each one fits, so you can choose.

## In short

| | SEM | evcc | EMHASS | openWB |
|---|---|---|---|---|
| Runs | Inside Home Assistant, installed with HACS | Its own app; links to Home Assistant | Home Assistant add-on | Its own controller, usually the openWB box |
| Main job | Car, battery, heat pump, hot water and switch loads together | Car charging | Plans loads and battery by optimization | Car charging on its own wallbox |
| Hardware | Uses the entities your Home Assistant already has, many brands | Talks to chargers, meters and car clouds directly | Uses Home Assistant entities | Mainly openWB wallboxes |
| Acts by itself | Yes | Yes | No: you write the automations that follow its plan | Yes |
| Plan you can read | Next 24 hours, with the reason for each run | Charging plans per car | Optimized schedule | Charging plans |
| Dashboard | Included | Included (own web page) | Build your own | Included |

## Choose SEM when

- Your hardware is already in Home Assistant and you want one system for all of it.
- You want the car, battery and heat pump to share the sun and the cheap hours.
- You want to see what it would do first: SEM starts in watch-only mode.

## Choose another tool when

- **evcc:** you mainly charge cars, want car data straight from the car maker's
  cloud, or need fuse limits for several circuits.
- **EMHASS:** you want a full mathematical optimizer and are happy to write the
  automations yourself.
- **openWB:** you own an openWB wallbox and want it to manage itself.

They can also work together. For example, evcc can charge the car while SEM
looks after the battery and the heat pump. Give each device to one tool only,
so they do not both send it commands.

SEM is not linked to these projects. Corrections are welcome in
[Discussions](https://github.com/traktore-org/sem-community/discussions).
