To run this project you will need to install these dependencies

python -m pip install pymem customtkinter sounddevice numpy pillow

and run the app like this

python prox_app.py


OVERVIEW
 - Here first you can set input and output devices (if default is picking a device that you don't want) 
 - You can set binds to your liking and sound levels I think these are pretty self explanatory 
 - "Auto voice beyond range plays over the radio" works if both PROXIMITY AND RADIO are on AUTO and you want it to change to RADIO when you are out of hearing range (if you turn it off while both are AUTO you will have only PROXIMITY)
 - At the bottom you have players block where you will see each player with their display name and be able to adjust their general volume

CONNECTION
 - In the first input field you just type a name that you want your friends to see on their app
 - Right after it is server field where you will type the Radmin IP of the friend that is hosting the proximity chat (if you are hosting type your Radmin IP and tick "I'm hosting the server on this PC")

GAME OFFSETS
 - I don't recommend touching anything in this app cus it can mess with your app functionality 
 - (!!!) If the app is not reading your coordinates properly (if it's something weird like all zeros or something like that) you can try standing 20m away from your friend for whom the app works and type his coordinates in "Their position" field and press Calibrate (memory scan) and if it doesn't fix your game I'm sorry but it's not going to work for now
 -  In the LIVE part you can see the coordinates of everyone that's connected on the app

CONSOLE
 - In this tab you can basically see the console output of the app
