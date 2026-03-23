# Function to check if a number is even or odd
def check_even_odd(number):
    if number % 2 == 0:
        return "Even"
    else:
        return "Odd"

# Main program
if __name__ == "__main__":
    try:
        # Accept input from the user
        user_input = int(input("Enter an integer: "))
        
        # Check and print whether the number is even or odd
        result = check_even_odd(user_input)
        print(f"The number {user_input} is {result}.")
    
    except ValueError:
        print("Invalid input. Please enter a valid integer.")