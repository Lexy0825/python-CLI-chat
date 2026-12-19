import socket
import threading
import random
import string
import os
import time

# Funzione per generare un codice alfanumerico casuale
def generate_admin_code(length=6):
    return ''.join(random.choices(string.ascii_uppercase + string.digits, k=length))

# Funzione per gestire ogni client
def handle_client(conn, addr, clients, nicknames, banned_ips, admin_code, live_chat):
    print(f"Connessione da {addr} stabilita!")
    
    # Verifica se l'IP è bannato
    if addr[0] in banned_ips:
        conn.sendall("SEI STATO BANNATO".encode())
        print(f"Client {addr} è stato bannato.")
        conn.close()  # Chiudi la connessione con il client bannato
        return

    # Chiediamo il nickname
    conn.sendall("Inserisci il tuo nickname: ".encode())  
    nickname = conn.recv(1024).decode()  # Legge il nickname
    nicknames[conn] = nickname  # Memorizza il nickname del client
    
    print(f"Client {addr} ha scelto il nickname {nickname}")
    clients.append((addr, conn))

    while True:
        try:
            data = conn.recv(1024)  # Riceve un messaggio dal client
            if not data:
                break  # Se non ci sono dati, termina la connessione
            
            message = data.decode()

            # Verifica se l'IP è bannato prima di processare il messaggio
            if addr[0] in banned_ips:
                conn.sendall("SEI STATO BANNATO".encode())
                print(f"Client {addr} è stato bannato.")
                conn.close()  # Chiudi la connessione con il client bannato
                break

            # Comando di ban
            if message.startswith("/ban"):
                parts = message.split(" ")
                if len(parts) == 3 and parts[2] == admin_code:
                    banned_ip = parts[1].strip("[]")
                    if banned_ip not in banned_ips:
                        banned_ips.append(banned_ip)
                        conn.sendall(f"{banned_ip} è stato bannato.".encode())
                        print(f"IP {banned_ip} è stato bannato.")
                        broadcast_message(f"Il client con IP {banned_ip} è stato bannato.\n", conn, clients)
                    else:
                        conn.sendall(f"{banned_ip} è già stato bannato.".encode())
                else:
                    conn.sendall("Codice amministratore errato o formato comando non valido.".encode())
                continue

            # Formattiamo il messaggio come "[IP client] nickname: messaggio"
            formatted_message = f"[{addr[0]}] {nicknames[conn]}: {message}\n"
            live_chat.append(formatted_message)  # Aggiungi il messaggio alla live chat
            print(f"Messaggio ricevuto da {addr}: {message}")
            
            # Invia il messaggio a tutti i client tranne il mittente
            broadcast_message(formatted_message, conn, clients)

        except Exception as e:
            print(f"Errore durante la gestione del client {addr}: {e}")
            break
    
    # Rimuovi il client dalla lista se ancora presente
    if conn in clients:
        clients.remove((addr, conn))  # Rimuovi il client dalla lista
        del nicknames[conn]  # Rimuovi il nickname

    print(f"Connessione da {addr} chiusa.")
    conn.close()

# Funzione per inviare un messaggio a tutti i client connessi tranne il mittente
def broadcast_message(message, sender_conn, clients):
    for client in clients:
        if client[1] != sender_conn:  # Evita di inviare il messaggio al mittente
            try:
                client[1].sendall(message.encode())  # Invia il messaggio formattato
            except:
                clients.remove(client)  # Rimuove il client se la connessione è chiusa

# Funzione per avviare il server
def start_server():
    server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_socket.bind(('0.0.0.0', 16161))  # Ascolta su tutte le interfacce di rete
    server_socket.listen(5)  # Permette fino a 5 connessioni in coda

    # Genera e stampa il codice admin
    admin_code = generate_admin_code()
    print("\n=================================")
    print(f"Admin code: {admin_code}")
    print("=================================\n")
    
    print("Server in ascolto sulla porta 16161...")
    clients = []  # Lista dei client connessi
    nicknames = {}  # Dizionario per memorizzare i nickname dei client
    banned_ips = []  # Lista per memorizzare gli IP bannati
    live_chat = []  # Lista per memorizzare i messaggi della live chat

    while True:
        # Accetta le connessioni in ingresso
        conn, addr = server_socket.accept()
        print(f"Nuovo client connesso: {addr}")

        # Avvia un nuovo thread per gestire il client
        thread = threading.Thread(target=handle_client, args=(conn, addr, clients, nicknames, banned_ips, admin_code, live_chat))
        thread.start()

if __name__ == "__main__":
    start_server()
